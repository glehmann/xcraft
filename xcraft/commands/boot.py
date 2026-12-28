"""xcraft vm boot-iso."""

from __future__ import annotations

import atexit
import contextlib
import functools
import shutil
import subprocess
import tempfile
import urllib.parse
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.markup import escape

from xcraft import process
from xcraft.commands import (
    Arch,
    Dev,
    Final,
    Key,
    Local,
    Locked,
    NoCheck,
    dev_ident,
    package_argument,
    staged,
    unprepared_project,
)
from xcraft.commands.iso import made_iso, made_netinstall
from xcraft.commands.vm import Headless, check_port, session_options, show
from xcraft.display import activity, console, download_progress, warn
from xcraft.distribution.publish import REPO, snapshot_tree
from xcraft.distribution.upload import SUMS
from xcraft.machines import vm
from xcraft.project import Project, StorageName

_VM, _FIRMWARE, _INSTALLATION = "Virtual machine", "Firmware", "Installation"
"""The panels of the options."""


def _check_host(arch: str, accel: str, *, new_disk: bool, bios: bool, disk_bus: vm.DiskBus | None) -> None:
    if arch not in {"x86_64", "x86_64_v2", "aarch64"}:
        msg = "Supported VM architectures: x86_64, x86_64_v2 and aarch64."
        raise typer.BadParameter(msg)
    if bios and vm.qemu_arch(arch) != "x86_64":
        msg = f"--bios requires x86. Use UEFI for {arch}."
        raise typer.BadParameter(msg)
    if disk_bus == "sata" and vm.qemu_arch(arch) != "x86_64":
        msg = f"--disk-bus sata requires x86. The {arch} virt machine has no SATA controller."
        raise typer.BadParameter(msg)
    vm.check_tools(accel, new_disk=new_disk, arch=arch)


def _answer_file(project: Project, answers: list[str]) -> str:
    try:
        return vm.answer_file(project, answers)
    except RuntimeError as e:
        raise typer.BadParameter(str(e), param_hint="--unattended") from e
    except ValueError as e:
        raise typer.BadParameter(str(e), param_hint="--answer") from e


def _downloaded_iso(project: Project, url: str, sha256: str | None = None) -> Path:
    """Return the ISO of `url`, downloaded to a temporary directory of .xcraft/tmp/, removed when xcraft vm boot-iso
    exits: QEMU keeps reading it then, after --background. Fail when it does not have the `sha256` given.
    """
    (tmp := project.state / "tmp").mkdir(parents=True, exist_ok=True)
    atexit.register(shutil.rmtree, work := Path(tempfile.mkdtemp(prefix="boot-", dir=tmp)), ignore_errors=True)
    iso = work / (Path(urllib.parse.urlparse(url).path).name or "image.iso")
    with activity(f"downloading {url}") as on_line:
        process.download(url, iso, download_progress(on_line))
    if sha256 and process.sha256_of(iso) != sha256:
        msg = f"{url} can't be booted. Its SHA-256 checksum differs from the value in {SUMS}"
        raise RuntimeError(msg)
    return iso


def _published(project: Project, stage: str, source: StorageName, *, netinstall: bool) -> tuple[str, str, str]:
    """Return the URL of the ISO of the architecture published in `stage` of the storage `source`, the netinstall one
    with `netinstall`, its SHA-256, and the URL of the repository of the stage. The URLs are the public ones, and the
    ISO is the one of its SHA256SUMS.
    """
    if not (storage := project.config.remote.get(source)) or not storage.url:
        msg = f"No public URL configured for remote {source} in xcraft.toml."
        raise typer.BadParameter(msg, param_hint="--from")
    published, base = staged(project, stage), storage.url.rstrip("/")
    isos = f"{base}/{snapshot_tree(published, 'isos', 'latest')}"
    with project.tmp_dir("sums") as work:
        try:
            process.download(f"{isos}/{SUMS}", work / SUMS)
        except OSError as e:
            msg = f"Download of {isos}/{SUMS} failed: {e}. The ISO to boot is unknown. The stage may have none."
            raise typer.BadParameter(msg, param_hint="--stage") from e
        sums = {
            (words := line.split())[-1]: words[0] for line in (work / SUMS).read_text().splitlines() if line.strip()
        }
    suffix = f"-{project.arch}{'-netinstall' if netinstall else ''}.iso"
    if len(found := [name for name in sums if name.endswith(suffix)]) != 1:
        msg = (
            f"Expected exactly one ISO ending in {suffix} in {isos}/{SUMS}. Listed files: "
            f"{', '.join(sums) or 'nothing'}"
        )
        raise typer.BadParameter(msg, param_hint="--stage")
    return (
        f"{isos}/{found[0]}",
        sums[found[0]],
        f"{base}/{snapshot_tree(published, 'repos', 'latest')}/{REPO}/{project.arch}/",
    )


def _booted_iso(
    project: Project,
    ident: str | None,
    key: str | None,
    iso: str | None,
    *,
    stage: str | None,
    source: StorageName,
    netinstall: bool,
    local: bool,
    locked: bool,
    nocheck: bool,
    only: list[str] | None,
) -> tuple[Path, str | None]:
    """Return the ISO to boot: `iso`, a file or downloaded, or the one published in `stage`, downloaded, or else the
    one of the checkout, made or found; with `netinstall`, the URL of its repository for the VM, of the stage, or of
    the checkout, served while xcraft vm boot-iso runs, see vm.served_directory().
    """
    repository = None
    if stage:
        url, sha256, repository = _published(project, stage, source, netinstall=netinstall)
        found = _downloaded_iso(project, url, sha256)
    elif iso:
        return (_downloaded_iso(project, iso) if "://" in iso else Path(iso)), None
    elif netinstall:
        project.frozen = locked
        found, snapshot = made_netinstall(project, ident, key, nocheck=nocheck, only=only)
        repository = f"http://{vm.HOST}:{vm.served_directory(snapshot).server_address[1]}/"
    else:
        project.frozen = locked
        found = made_iso(project, ident, key, local=local, nocheck=nocheck, only=only)
    console.print(f"[bold green]✓[/] {found}")
    if netinstall:
        console.print(f"Installer repository URL for the VM: {repository}")
    return found, repository if netinstall else None


_STOPS = {
    "guest-shutdown": "the guest powered off",
    "guest-panic": "the guest kernel, or Xen, panicked",
    "host-qmp-quit": "QEMU was told to quit, like by xcraft vm stop --force",
    "host-signal": "QEMU was stopped by a signal",
}
"""What stopped the VM, by the reason of the SHUTDOWN event of QEMU, but the installer asking to reboot."""


def _failure(reason: str | None, vm_dir: Path, *, unattended: bool) -> str | None:
    """Return why the installation failed, by the `reason` QEMU stopped for, or None once the installer asked to reboot.
    With `unattended`, its log must say it succeeded too: it reboots after a failure as well.
    """
    if reason != "guest-reset":
        why = _STOPS.get(reason or "", f"QEMU stopped: {reason}" if reason else "QEMU stopped without telling why")
        return f"{why}. The installer did not request a reboot. See {vm_dir / 'serial.log'}"
    log = vm_dir / vm.INSTALL_LOG
    if unattended and (failed := vm.installation_failure(log.read_text(errors="replace") if log.exists() else "")):
        return f"{failed}\nsee {log}"
    return None


def _ended(
    proc: subprocess.Popen[bytes], vm_dir: Path, arch: str, events: vm.Monitor, *, unattended: bool, start: bool
) -> None:
    """Wait for the end of the installer of the VM, and fail unless it installed the system. With `start`, boot the
    installed disk then, in the same QEMU, paused meanwhile.
    """
    if failed := _failure(vm.wait(proc, vm_dir, events, paused=start), vm_dir, unattended=unattended):
        if start:  # paused, when the installer rebooted after it failed
            vm.stop(vm_dir)
        console.print(f"[bold red]✗[/] {escape(failed)}")
        raise typer.Exit(1)
    then = (
        "Starting the installed system."
        if start
        else f"To boot from disk, run xcraft vm{session_options(vm_dir, arch)} start"
    )
    console.print(f"[bold green]✓[/] The installer requested a reboot. {escape(then)}")
    if start:
        vm.boot_disk(vm_dir)


def boot_iso(
    ctx: typer.Context,
    packages: Annotated[
        list[str] | None, package_argument("Build only these packages when creating a partial ISO.")
    ] = None,
    iso: Annotated[
        str | None,
        typer.Option(
            help="Boot a local ISO or an HTTP(S) URL. xcraft removes the temporary download when the command exits.",
            show_default=False,
        ),
    ] = None,
    stage: Annotated[
        str | None,
        typer.Option(
            help="Download the ISO from isos/<release>/<stage>/latest/ on the selected remote. With --netinstall, "
            "use the stage's netinstall ISO and repository.",
            show_default=False,
        ),
    ] = None,
    source: Annotated[
        StorageName,
        typer.Option("--from", help="Select the remote for --stage."),
    ] = "main",
    netinstall: Annotated[
        bool,
        typer.Option(
            "--netinstall",
            help="Boot the netinstall ISO to download packages during installation. Without --stage, xcraft serves "
            "the local snapshot over HTTP at the URL shown and must stay in the foreground. Incompatible with "
            "--iso.",
            rich_help_panel=_INSTALLATION,
        ),
    ] = False,
    disk: Annotated[
        Path | None,
        typer.Option(
            help="Use this virtual disk, creating it if missing. Defaults to disk.qcow2 in the session directory.",
            rich_help_panel=_VM,
        ),
    ] = None,
    disk_size: Annotated[
        str,
        typer.Option(
            help="Set the size of new disks, including the blank test disk disk2.qcow2 in the session directory. "
            "Existing disks keep their size.",
            rich_help_panel=_VM,
        ),
    ] = "80G",
    disk_bus: Annotated[
        vm.DiskBus | None,
        typer.Option(
            help="Select sata, scsi (virtio-scsi) or nvme (one controller per disk). Defaults to sata on x86 and "
            "scsi on aarch64. Unattended installs target the first disk by default.",
            show_default=False,
            rich_help_panel=_VM,
        ),
    ] = None,
    memory: Annotated[
        int, typer.Option(min=512, help="Allocate this many MiB of RAM to the VM.", rich_help_panel=_VM)
    ] = 8192,
    cpus: Annotated[int, typer.Option(min=1, help="Set the virtual CPU count.", rich_help_panel=_VM)] = 4,
    ssh_port: Annotated[
        int | None,
        typer.Option(
            min=0,
            max=65535,
            help="Forward this localhost port to SSH in the VM. Defaults to the first free port starting at 2222. "
            "Use 0 to disable forwarding.",
            show_default=False,
            rich_help_panel=_VM,
        ),
    ] = None,
    headless: Headless = False,
    background: Annotated[
        bool,
        typer.Option(
            "--background",
            help="Return when QEMU starts. Use --headless to hide the window.",
            rich_help_panel=_VM,
        ),
    ] = False,
    start: Annotated[
        bool,
        typer.Option(
            "--start",
            help="Boot from disk in the same VM without the ISO after the installer requests a reboot. "
            "Incompatible with --background.",
            rich_help_panel=_VM,
        ),
    ] = False,
    vm_dir: Annotated[
        Path | None,
        typer.Option(
            help="Store the session in this directory. Defaults to .xcraft/vm/<arch>. Destroying the VM deletes the "
            "entire directory.",
            rich_help_panel=_VM,
        ),
    ] = None,
    bios: Annotated[
        bool,
        typer.Option(
            "--bios",
            help="Use legacy BIOS on x86. Incompatible with UEFI firmware options, --kernel-args and --unattended.",
            rich_help_panel=_FIRMWARE,
        ),
    ] = False,
    firmware_code: Annotated[
        Path | None,
        typer.Option(
            help="Use this UEFI CODE image (OVMF or AAVMF). Requires --firmware-vars.", rich_help_panel=_FIRMWARE
        ),
    ] = None,
    firmware_vars: Annotated[
        Path | None,
        typer.Option(
            help="Use this UEFI VARS template for new sessions. Requires --firmware-code.", rich_help_panel=_FIRMWARE
        ),
    ] = None,
    accel: Annotated[
        Literal["kvm", "tcg"] | None,
        typer.Option(
            help="Use KVM or TCG software emulation. Defaults to KVM for the host architecture, except on aarch64 "
            "without EL2 for Xen. Otherwise defaults to TCG.",
            show_default=False,
            rich_help_panel=_VM,
        ),
    ] = None,
    qemu_arg: Annotated[
        list[str] | None,
        typer.Option(
            "--qemu-arg", help="Pass an argument to QEMU. Use --qemu-arg=-option. Repeatable.", rich_help_panel=_VM
        ),
    ] = None,
    kernel_args: Annotated[
        str | None,
        typer.Option(
            help="Append arguments to the default GRUB entry, for example rt_answerfile=<url>. Requires UEFI.",
            rich_help_panel=_INSTALLATION,
        ),
    ] = None,
    unattended: Annotated[
        bool,
        typer.Option(
            "--unattended",
            help="Have QEMU supply the answer file configured as unattended in \\[iso]. Requires UEFI.",
            rich_help_panel=_INSTALLATION,
        ),
    ] = False,
    answer: Annotated[
        list[str] | None,
        typer.Option(
            "--answer",
            help="Set element text with NAME=VALUE, an element attribute with NAME.ATTR=VALUE or an installation "
            "attribute with .ATTR=VALUE. Missing entries are created. Requires --unattended. Repeatable.",
            show_default=False,
            rich_help_panel=_INSTALLATION,
        ),
    ] = None,
    fast: Annotated[
        bool,
        typer.Option(
            "--fast",
            help="Apply the fast settings from \\[iso] before --answer for faster test installations. These may "
            "skip signature checks. Requires --unattended.",
            rich_help_panel=_INSTALLATION,
        ),
    ] = False,
    locked: Locked = False,
    arch: Arch = None,
    key: Key = None,
    dev: Dev = None,
    final: Final = False,
    nocheck: NoCheck = False,
    local: Local = False,
) -> None:
    """Boot the XCP-ng installer in a local QEMU VM.

    By default, build or reuse the ISO for this checkout. Packages whose build IDs differ from the main branch get
    development builds unless you use --final. Naming packages creates a partial image. See xcraft iso. To boot an
    existing image, specify --iso or --stage.

    As with xcraft iso, a configured builder creates the ISO unless you use --local. Add --local to use --final or
    --key in that case. Local netinstall images are always prepared here.

    The VM reuses its disks between runs. Installation can overwrite existing data. By default, the VM exits when
    the installer requests a reboot. Use xcraft vm start to boot from disk, or add --start to do this automatically.

    In the foreground, an unexpected stop or a Linux or Xen panic reported on the serial console or via pvpanic
    fails the command. An unattended installation can reboot after a failure, so xcraft also checks install.log for
    success with --unattended.
    """
    for refused, why in (
        (iso and stage, "Choose either --iso or --stage."),
        (
            start and background,
            "--start waits for the installer to request a reboot. Omit --background to use --start.",
        ),
        (
            netinstall and iso,
            "--netinstall requires the checkout or a published stage. Omit --iso.",
        ),
        (
            netinstall and background and not stage,
            "Local netinstall needs xcraft to keep serving the repository. Omit --background.",
        ),
        (iso and "://" not in iso and not Path(iso).is_file(), f"ISO file not found: {iso}"),
        (
            bios and (kernel_args or unattended),
            "--kernel-args and --unattended need UEFI to edit the GRUB menu. Omit --bios.",
        ),
        (bios and (firmware_code or firmware_vars), "--bios cannot be used with --firmware-code or --firmware-vars"),
        (answer and not unattended, "--answer needs --unattended"),
        (fast and not unattended, "--fast needs --unattended"),
    ):
        if refused:
            raise typer.BadParameter(why)
    check_port(ssh_port)
    ident = dev_ident(ctx, dev, final=final, nocheck=nocheck)
    project = unprepared_project(packages, arch=arch)
    # by a link which names the first disk whatever the order the kernel finds the two disks in
    primary = [f"primary-disk={vm.PRIMARY_DISKS[disk_bus or vm.default_disk_bus(project.arch)]}"]
    quick = project.config.iso.fast if fast else []
    answers = _answer_file(project, edits := primary + quick + (answer or [])) if unattended else None
    # its log on a virtio console, as the installer runs on the screen, see vm.qemu_command()
    unattended_args = f"rt_answerfile={vm.ANSWER_URL} log_console={vm.LOG_CONSOLE}"
    kernel_args = " ".join(filter(None, [unattended_args if unattended else "", kernel_args])) or None
    vm_dir = (vm_dir or project.state / "vm" / project.arch).resolve()
    disk = (disk or vm_dir / "disk.qcow2").resolve()
    disk2 = vm_dir / "disk2.qcow2"
    if disk.exists() and not disk.is_file():
        msg = f"The virtual disk path is not a file: {disk}"
        raise typer.BadParameter(msg)
    # but its disk: xcraft vm destroy deletes the directory
    ours = project.state.resolve() / "vm" in vm_dir.parents or (vm_dir / "session.json").exists()
    if not ours and vm_dir.is_dir() and any(path != disk for path in vm_dir.iterdir()):
        msg = (
            f"{vm_dir} contains files other than {disk} and has no saved VM session. Choose an empty "
            "directory. xcraft vm destroy deletes the entire directory."
        )
        raise typer.BadParameter(msg, param_hint="--vm-dir")
    accel = accel or vm.default_accel(project.arch)
    _check_host(project.arch, accel, new_disk=not (disk.exists() and disk2.exists()), bios=bios, disk_bus=disk_bus)
    ovmf = None if bios else vm.firmware(firmware_code, firmware_vars, project.arch)
    vm.check_stopped(vm_dir)
    image, repository = _booted_iso(
        project, ident, key, iso, stage=stage, source=source, netinstall=netinstall, local=local, locked=locked,
        nocheck=nocheck, only=packages,
    )  # fmt: skip
    if repository and answers:  # the repository of the netinstall ISO for its source
        answers = _answer_file(project, [*edits, f"source={repository}", "source.type=url"])
    with project.exclusive():
        vm.check_stopped(vm_dir)
        ssh_port = vm.free_port() if ssh_port is None else ssh_port
        vm_dir.mkdir(parents=True, exist_ok=True)
        for path in (disk, disk2):
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                with activity(f"creating the virtual disk {path.name}"):
                    process.run(["qemu-img", "create", "-q", "-f", "qcow2", str(path), disk_size])
        launch = vm.Launch(
            name=project.id,
            memory=memory,
            cpus=cpus,
            accel=accel,
            ovmf=ovmf,
            qemu_args=qemu_arg or [],
            arch=project.arch,
            disk_bus=disk_bus,
        )
        cmd = vm.qemu_command(
            vm_dir,
            launch,
            disk=disk,
            disk2=disk2,
            iso=image,
            ssh_port=ssh_port,
            headless=headless,
            events=not background,
            paused=start,
            answer=vm.answer_response(vm_dir, answers) if answers else None,
        )
        session = vm.Session(
            pid=0,
            arch=project.arch,
            disk=disk,
            disk2=disk2,
            iso=image.absolute(),
            ssh_port=ssh_port,
            command=cmd,
            launch=launch,
        )
        proc, events = vm.launch(vm_dir, session)
    with events or contextlib.nullcontext():
        show(vm_dir, session)
        if kernel_args:
            vm.boot_with(proc, vm_dir, kernel_args)
            process.log.debug("booted the default entry with %s", kernel_args)
        if events:
            _ended(proc, vm_dir, project.arch, events, unattended=unattended, start=start)


@functools.wraps(boot_iso)
def boot(*args: object, **kwargs: object) -> None:
    """Run xcraft vm boot-iso, by its former name, with a warning."""
    warn("xcraft boot is deprecated and will be removed. Use xcraft vm boot-iso")
    boot_iso(*args, **kwargs)  # ty: ignore[invalid-argument-type]
