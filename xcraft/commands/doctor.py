"""xcraft doctor."""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
from typing import Annotated

import typer

from xcraft import process
from xcraft.buildenv import host
from xcraft.display import console
from xcraft.machines import builders, hosts, vm
from xcraft.machines.hosts import ssh_host
from xcraft.project import Project, ProjectNotFoundError
from xcraft.storage import remote

_MARKS = {"ok": "[green]✓[/]", "warning": "[yellow]![/]", "error": "[red]✗[/]"}
_TOOLS = {
    # what each tool is needed for, and whether xcraft cannot work at all without it
    "git": ("by the build IDs, and xcraft import, bump and patchset", True),
    "git-lfs": ("by xcraft import, for the archives of the packaging repositories", False),
    "gpg": ("to sign the packages", False),
    "rsync": ("by the remote builders and xcraft repo --host", False),
    "ssh": ("by the remote builders and xcraft repo --host", False),
    "qemu-img": ("by xcraft vm boot-iso, to create virtual disks", False),
}

_BUILDER_TOOLS = dict.fromkeys([t for t in builders.TOOLS if t != "podman"], ("by the builds of the builder", True))


def _podman() -> tuple[list[tuple[str, str]], list[str], list[host.Fix]]:
    """Return the checks of podman, the tools it misses, and the other fixes it needs."""
    if os.geteuid() == 0:
        return [("error", "Podman: xcraft requires rootless Podman. Run xcraft as a regular user.")], [], []
    if not shutil.which("podman"):
        return [("error", "Podman is missing. xcraft needs it to run builds in containers.")], ["podman"], []
    info = ["podman", "info", "--format", "{{.Version.Version}} {{.Host.Security.Rootless}}"]
    podman = process.run(info, check=False, capture=True)
    if podman.returncode == 0:
        version, rootless = podman.stdout.split()
        if rootless != "true":  # like a podman remote of root
            return (
                [("error", f"Podman {version} is running with root privileges. xcraft requires rootless Podman.")],
                [],
                [],
            )
        return [("ok", f"podman {version}, rootless")], [], []
    error = (podman.stderr.strip().splitlines() or ["failed"])[-1]
    checks = [("error", f"Rootless Podman failed to run: {error}")]
    if shutil.which("newuidmap"):
        return checks, [], host.subid_fixes(getpass.getuser())
    checks.append(("error", "Rootless Podman requires newuidmap, which is missing."))
    return checks, ["newuidmap"], host.subid_fixes(getpass.getuser())


def _storage(project: Project) -> list[tuple[str, str]]:
    """Return the checks of the remote storage: the main one, and the credentials of the buckets the developers push to,
    not those of `trusted_keys` only, which CI writes.
    """
    checks = []
    if storage := project.config.remote.get("main"):
        try:
            remote.exists(storage, "index.html")
            checks.append(("ok", f"remote storage: {storage.url}"))
        except remote.RemoteError as e:
            checks.append(("warning", f"Remote storage unavailable: {e}"))
    storages = project.config.remote.values()
    for name in sorted({s.credentials_name for s in storages if s.s3_endpoint}):
        if found := remote.credentials(name):
            checks.append(("ok", f"S3 credentials '{name}' found in {found.source}."))
        elif any(s.credentials_name == name and not s.trusted_keys for s in storages):
            checks.append(("warning", f"Missing S3 credentials '{name}' for xcraft push. See xcraft login --help"))
    return checks


def _vm(project: Project | None) -> tuple[list[tuple[str, str]], list[str]]:
    """Return the checks of QEMU, the UEFI firmware and the acceleration of the VMs of xcraft vm boot-iso, for x86 and
    the architectures of `project`, and the tools missing.
    """
    checks: list[tuple[str, str]] = []
    missing: list[str] = []
    arches = dict.fromkeys(["x86_64", *(vm.qemu_arch(p.arch) for p in (project.all_platforms() if project else []))])
    for arch in arches:
        if path := shutil.which(tool := f"qemu-system-{arch}"):
            checks.append(("ok", f"{tool}: {path}"))
        else:
            checks.append(
                ("warning", f"{tool}: not found, needed by xcraft vm boot-iso, to run the installer VMs of {arch}")
            )
            missing.append(tool)
        try:
            code, _ = vm.firmware(None, None, arch)
            checks.append(("ok", f"UEFI firmware of {arch}: {code}"))
        except RuntimeError as exc:
            checks.append(("warning", f"UEFI firmware of {arch}: {exc}"))
            missing.append("aavmf" if arch == "aarch64" else "ovmf")
        if arch != os.uname().machine:
            checks.append(("warning", f"KVM: the {arch} installer VMs need an {arch} host, emulated with TCG here"))
        elif not os.access("/dev/kvm", os.R_OK | os.W_OK):
            checks.append(
                ("warning", "KVM: enable it and grant access to /dev/kvm, or use xcraft vm boot-iso --accel tcg")
            )
        elif vm.default_accel(arch) == "tcg":
            checks.append(
                ("warning", f"KVM: no EL2 for Xen, needing kvm-arm.mode=nested and QEMU 10.1: {arch} emulated with TCG")
            )
        else:
            checks.append(("ok", f"KVM: /dev/kvm is accessible, for the {arch} installer VMs"))
    return checks, missing


def _builders(project: Project | None) -> tuple[list[tuple[str, str]], list[str]]:
    """Return the checks of the builders of the architectures of `project`, or all, and those to provision."""
    checks: list[tuple[str, str]] = []
    failing: list[str] = []
    for arch, name in builders.builders().items():
        if project and arch not in {p.arch for p in project.all_platforms()}:
            continue
        try:
            with hosts.connected(ssh_host(name)) as builder:
                builders.check(builder)
            checks.append(("ok", f"builder of {arch}: {name}"))
        except builders.BuilderError as e:
            checks.append(("error", f"builder of {arch}: {e}"))
            failing.append(name)
        except subprocess.CalledProcessError:
            checks.append(("error", f"The {arch} builder {name} is unreachable over SSH."))
    return checks, failing


def _checks(project: Project | None, *, builder: bool = False) -> tuple[list[tuple[str, str]], list[host.Fix]]:
    """Return the checks of the host, their state and findings, and their fixes; of what a builder needs only, with
    `builder`.
    """
    checks, missing, fixes = _podman()
    for tool, (needed, required) in (_BUILDER_TOOLS if builder else _TOOLS).items():
        if path := shutil.which(tool):
            checks.append(("ok", f"{tool}: {path}"))
        else:
            checks.append(("error" if required else "warning", f"{tool}: not found, needed {needed}"))
            missing.append(tool)
    if not builder:
        vm_checks, vm_missing = _vm(project)
        checks += vm_checks
        missing += vm_missing
    if project:
        built = builders.builders()
        for arch in (p.arch for p in project.all_platforms() if not p.native):
            if arch in built:
                continue  # built natively, see _builders()
            if problem := host.emulation_problem(arch):
                checks.append(("warning", problem))
                if not host.emulator(arch):
                    missing.append(f"qemu-{arch}")
                fixes += host.emulation_fix(arch)
            else:
                checks.append(("ok", f"emulation of {arch}"))
        checks += _storage(project)
    install = host.install_fixes(missing)
    if missing and not install:
        checks.append(("warning", f"install {', '.join(missing)} with the package manager of the distribution"))
    # the installs first, and each command once, like the creation of /etc/binfmt.d/ for several architectures
    return checks, list({str(fix): fix for fix in [*install, *fixes]}.values())


def _show_fixes(fixes: list[host.Fix], failing: list[str], *, builder: bool) -> None:
    if failing:
        console.print(
            "On failing configured builders, xcraft doctor --fix installs uv over SSH, then runs "
            "xcraft doctor --fix there, which asks for confirmation."
        )
    if fixes:
        console.print(
            f"Run xcraft doctor{' --builder' if builder else ''} --fix to review and apply these local commands:\n"
            + "".join(f"  {f}\n" for f in fixes),
            end="",
            markup=False,
        )


def doctor(
    fix: Annotated[
        bool,
        typer.Option(
            "--fix",
            help="Install missing tools, configure Podman and emulation, and provision builders. xcraft asks "
            "before running local fixes.",
        ),
    ] = False,
    builder: Annotated[
        bool,
        typer.Option("--builder", help="Check this machine only for requirements that apply to a builder."),
    ] = False,
) -> None:
    """Check host and builder requirements and suggest fixes.

    xcraft checks the configured builders. $XCRAFT_BUILDERS overrides ~/.config/xcraft/config.toml. With --fix,
    xcraft provisions failing builders using an account with sudo access. It installs uv over SSH, then runs xcraft
    doctor --fix there, which asks for confirmation.
    """
    try:
        project = None if builder else Project.find()
    except ProjectNotFoundError:
        if "XCRAFT_PROJECT" in os.environ:
            raise
        project = None
    checks, fixes = _checks(project, builder=builder)
    done: set[str] = set()
    # an install can make other fixes possible, like registering the emulator it installs
    while fix and fixes and not done >= {str(f) for f in fixes}:
        console.print("Proposed fixes for this host:\n" + "".join(f"  {f}\n" for f in fixes), end="", markup=False)
        typer.confirm("Run these commands?", abort=True)
        for f in fixes:
            f.run()
        done |= {str(f) for f in fixes}
        checks, fixes = _checks(project, builder=builder)
    builder_checks, failing = ([], []) if builder else _builders(project)
    if fix and failing:
        for name in failing:
            builders.provision(name)
        builder_checks, _ = _builders(project)
    checks += builder_checks
    for state, what in checks:
        console.print(f"{_MARKS[state]} {what}")
    if not fix:
        _show_fixes(fixes, failing, builder=builder)
    if any(state == "error" for state, _ in checks):
        raise typer.Exit(1)
