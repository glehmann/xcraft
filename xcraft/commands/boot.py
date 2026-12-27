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
from xcraft.commands.vm import check_port, show
from xcraft.display import activity, console, download_progress, warn
from xcraft.distribution.publish import REPO, snapshot_tree
from xcraft.distribution.upload import SUMS
from xcraft.machines import vm
from xcraft.project import Project, StorageName

_VM, _FIRMWARE, _INSTALLATION = "Virtual machine", "Firmware", "Installation"
"""The panels of the options."""


def _check_host(arch: str, accel: str, *, new_disk: bool, bios: bool, disk_bus: vm.DiskBus | None) -> None:
    if arch not in {"x86_64", "x86_64_v2", "aarch64"}:
        msg = "boot currently supports x86_64, x86_64_v2 and aarch64 only"
        raise typer.BadParameter(msg)
    if bios and vm.qemu_arch(arch) != "x86_64":
        msg = f"--bios is for x86 only, not {arch}, which boots with UEFI"
        raise typer.BadParameter(msg)
    if disk_bus == "sata" and vm.qemu_arch(arch) != "x86_64":
        msg = f"--disk-bus sata is for x86 only, not {arch}, whose virt machine has no SATA"
        raise typer.BadParameter(msg)
    vm.check_tools(accel, new_disk=new_disk, arch=arch)


def _check_options(
    *,
    bios: bool,
    kernel_args: str | None,
    unattended: bool,
    answer: list[str] | None,
    fast: bool,
    netinstall: bool,
    iso: str | None,
    stage: str | None,
    background: bool,
    start: bool,
) -> None:
    if iso and stage:
        msg = "--iso and --stage both give the ISO to boot"
        raise typer.BadParameter(msg)
    if start and background:
        msg = "--background returns before the installer asks to reboot, so --start can't start the installed disk then"
        raise typer.BadParameter(msg)
    if netinstall and iso:
        msg = (
            "--netinstall boots the netinstall ISO of the checkout, or of --stage, with its repository: not with --iso"
        )
        raise typer.BadParameter(msg)
    if netinstall and background and not stage:
        msg = (
            "--netinstall serves the repository of the checkout while xcraft vm boot-iso runs, so not with --background"
        )
        raise typer.BadParameter(msg)
    if iso and "://" not in iso and not Path(iso).is_file():
        msg = f"no ISO file {iso}"
        raise typer.BadParameter(msg, param_hint="--iso")
    if bios and (kernel_args or unattended):
        msg = "--kernel-args and --unattended edit the GRUB menu of the ISO, so they can't be used with --bios"
        raise typer.BadParameter(msg)
    if answer and not unattended:
        msg = "--answer needs --unattended"
        raise typer.BadParameter(msg)
    if fast and not unattended:
        msg = "--fast needs --unattended"
        raise typer.BadParameter(msg)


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
        msg = f"{url} does not have the SHA-256 of its {SUMS}, so it can't be booted"
        raise RuntimeError(msg)
    return iso


def _published(project: Project, stage: str, source: StorageName, *, netinstall: bool) -> tuple[str, str, str]:
    """Return the URL of the ISO of the architecture published in `stage` of the storage `source`, the netinstall one
    with `netinstall`, its SHA-256, and the URL of the repository of the stage. The URLs are the public ones, and the
    ISO is the one of its SHA256SUMS.
    """
    if not (storage := project.config.remote.get(source)) or not storage.url:
        msg = f"the remote storage {source} has no public URL in xcraft.toml"
        raise typer.BadParameter(msg, param_hint="--from")
    published, base = staged(project, stage), storage.url.rstrip("/")
    isos = f"{base}/{snapshot_tree(published, 'isos', 'latest')}"
    with project.tmp_dir("sums") as work:
        try:
            process.download(f"{isos}/{SUMS}", work / SUMS)
        except OSError as e:
            msg = f"{isos}/{SUMS} can't be downloaded, so the stage has no ISO to boot: {e}"
            raise typer.BadParameter(msg, param_hint="--stage") from e
        sums = {
            (words := line.split())[-1]: words[0] for line in (work / SUMS).read_text().splitlines() if line.strip()
        }
    suffix = f"-{project.arch}{'-netinstall' if netinstall else ''}.iso"
    if len(found := [name for name in sums if name.endswith(suffix)]) != 1:
        msg = f"{isos}/{SUMS} lists no ISO ending with {suffix}, but {', '.join(sums) or 'nothing'}"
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
        console.print(f"the repository of the installer, for the VM: {repository}")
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
        return f"{why}, rather than the installer asking to reboot: see {vm_dir / 'serial.log'}"
    log = vm_dir / vm.INSTALL_LOG
    if unattended and (failed := vm.installation_failure(log.read_text(errors="replace") if log.exists() else "")):
        return f"{failed}\nsee {log}"
    return None


def _ended(proc: subprocess.Popen[bytes], vm_dir: Path, events: vm.Monitor, *, unattended: bool, start: bool) -> None:
    """Wait for the end of the installer of the VM, and fail unless it installed the system. With `start`, boot the
    installed disk then, in the same QEMU, paused meanwhile.
    """
    if failed := _failure(vm.wait(proc, vm_dir, events, paused=start), vm_dir, unattended=unattended):
        if start:  # paused, when the installer rebooted after it failed
            vm.stop(vm_dir)
        console.print(f"[bold red]✗[/] {escape(failed)}")
        raise typer.Exit(1)
    then = "starting the installed system" if start else "xcraft vm start boots the installed system"
    console.print(f"[bold green]✓[/] the installer finished and asked to reboot: {then}")
    if start:
        vm.boot_disk(vm_dir)


def boot_iso(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Packages to build, for a partial ISO of them.")] = None,
    iso: Annotated[
        str | None,
        typer.Option(
            help="Boot an existing ISO instead of making one: a file, or an http(s) URL, downloaded to a temporary "
            "directory removed when xcraft vm boot-iso exits.",
            show_default=False,
        ),
    ] = None,
    stage: Annotated[
        str | None,
        typer.Option(
            help="Boot the ISO published in this stage, in isos/<release>/<stage>/latest/ of --from, downloaded like "
            "a URL of --iso: with --netinstall, the netinstall one, whose installer installs from the repository of "
            "the stage.",
            show_default=False,
        ),
    ] = None,
    source: Annotated[
        StorageName,
        typer.Option("--from", help="Remote storage of --stage, by its name in xcraft.toml, \\[remote.<name>]."),
    ] = "main",
    netinstall: Annotated[
        bool,
        typer.Option(
            "--netinstall",
            help="Boot the netinstall ISO, made here, and serve its repository to the VM over HTTP, at the URL "
            "shown, for as long as xcraft vm boot-iso runs: the local snapshot it is made of. With --stage, boot the "
            "published one, with the repository of the stage. Not with --iso, nor with --background without --stage.",
            rich_help_panel=_INSTALLATION,
        ),
    ] = False,
    disk: Annotated[
        Path | None, typer.Option(help="Virtual disk. .xcraft/vm/<arch>/disk.qcow2 by default.", rich_help_panel=_VM)
    ] = None,
    disk_size: Annotated[
        str,
        typer.Option(
            help="Size of a new disk, and of the second one, disk2.qcow2 in the directory of the VM, blank for the "
            "tests needing one. Existing disks are not resized.",
            rich_help_panel=_VM,
        ),
    ] = "80G",
    disk_bus: Annotated[
        vm.DiskBus | None,
        typer.Option(
            help="Controller of the disks: sata, scsi (virtio-scsi) or nvme, a controller by disk, whose first disk "
            "--unattended answers. sata on x86 and scsi on aarch64 by default.",
            show_default=False,
            rich_help_panel=_VM,
        ),
    ] = None,
    memory: Annotated[int, typer.Option(min=512, help="VM memory in MiB.", rich_help_panel=_VM)] = 8192,
    cpus: Annotated[int, typer.Option(min=1, help="Number of virtual CPUs.", rich_help_panel=_VM)] = 4,
    ssh_port: Annotated[
        int | None,
        typer.Option(
            min=0,
            max=65535,
            help="Localhost port forwarded to SSH in the VM, the first free one from 2222 by default. 0 disables it.",
            show_default=False,
            rich_help_panel=_VM,
        ),
    ] = None,
    headless: Annotated[
        bool,
        typer.Option(
            "--headless", help="Disable the display window. Use xcraft vm for console access.", rich_help_panel=_VM
        ),
    ] = False,
    background: Annotated[
        bool,
        typer.Option(
            "--background",
            help="Return once QEMU runs, rather than when it exits. --headless drops the window.",
            rich_help_panel=_VM,
        ),
    ] = False,
    start: Annotated[
        bool,
        typer.Option(
            "--start",
            help="Boot the installed disk once the installer asks to reboot, in the same VM, without the ISO. Not "
            "with --background.",
            rich_help_panel=_VM,
        ),
    ] = False,
    vm_dir: Annotated[
        Path | None, typer.Option(help="Session directory. .xcraft/vm/<arch> by default.", rich_help_panel=_VM)
    ] = None,
    bios: Annotated[
        bool, typer.Option("--bios", help="Use legacy BIOS instead of UEFI, on x86 only.", rich_help_panel=_FIRMWARE)
    ] = False,
    firmware_code: Annotated[
        Path | None,
        typer.Option(
            help="UEFI firmware CODE image, OVMF or AAVMF; pair with --firmware-vars.", rich_help_panel=_FIRMWARE
        ),
    ] = None,
    firmware_vars: Annotated[
        Path | None,
        typer.Option(help="UEFI firmware VARS template, copied only for a new session.", rich_help_panel=_FIRMWARE),
    ] = None,
    accel: Annotated[
        Literal["kvm", "tcg"] | None,
        typer.Option(
            help="QEMU accelerator: kvm, or tcg for software emulation; kvm for the architecture of the host, when "
            "it gives aarch64 VMs EL2, for Xen, tcg otherwise, by default.",
            show_default=False,
            rich_help_panel=_VM,
        ),
    ] = None,
    qemu_arg: Annotated[
        list[str] | None,
        typer.Option(
            "--qemu-arg", help="Extra QEMU argument, repeatable. Use --qemu-arg=-option.", rich_help_panel=_VM
        ),
    ] = None,
    kernel_args: Annotated[
        str | None,
        typer.Option(
            help="Arguments added to the kernel command line of the ISO's default boot entry, in GRUB's editor, like "
            "rt_answerfile=<url> for an installation with another answer file. Not with --bios.",
            rich_help_panel=_INSTALLATION,
        ),
    ] = None,
    unattended: Annotated[
        bool,
        typer.Option(
            "--unattended",
            help="Install unattended, with the answer file of unattended in \\[iso] of xcraft.toml, which the VM gets "
            "from QEMU. Not with --bios.",
            rich_help_panel=_INSTALLATION,
        ),
    ] = False,
    answer: Annotated[
        list[str] | None,
        typer.Option(
            "--answer",
            help="NAME=VALUE sets the text of the element NAME of the unattended answer file, NAME.ATTR=VALUE an "
            "attribute of it, each added when missing, like primary-disk.fs-type=ext4, and .ATTR=VALUE an attribute of "
            "the installation, like .mode=upgrade. Repeatable. "
            "Needs --unattended.",
            show_default=False,
            rich_help_panel=_INSTALLATION,
        ),
    ] = None,
    fast: Annotated[
        bool,
        typer.Option(
            "--fast",
            help="Change the unattended answer file with fast in \\[iso] of xcraft.toml, before --answer, for a faster "
            "installation, without what tests do not need, like the checks of the signatures. Needs --unattended.",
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
    """Build the installation ISO and boot its installer in a local QEMU VM, on a virtual disk created when missing.

    Like xcraft build, the ISO has the development builds of the packages whose build ID is not the main branch's,
    unless --final; with packages, it is a partial one, of those built only, see xcraft iso. It is made on the builder
    of the architecture, if any, unless --local, which --final and --key need then.

    The disk persists between runs. The installer VM exits when it requests a reboot, which tells it finished: xcraft vm
    start then boots the installed disk, without the ISO. The other commands of xcraft vm inspect or stop it. In the
    foreground, it fails when the VM stops otherwise, like powered off, or by a panic of the kernel or of Xen, on the
    serial console or by the pvpanic driver; with --unattended, unless the installer's log, in install.log of the
    session, says it succeeded, as it asks to reboot after a failure too.
    """
    _check_options(
        bios=bios, kernel_args=kernel_args, unattended=unattended, answer=answer, fast=fast, netinstall=netinstall,
        iso=iso, stage=stage, background=background, start=start,
    )  # fmt: skip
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
        msg = f"virtual disk is not a file: {disk}"
        raise typer.BadParameter(msg)
    # but its disk: xcraft vm destroy deletes the directory
    ours = project.state.resolve() / "vm" in vm_dir.parents or (vm_dir / "session.json").exists()
    if not ours and vm_dir.is_dir() and any(path != disk for path in vm_dir.iterdir()):
        msg = (
            f"{vm_dir} has no saved VM session, and other files than the disk {disk}, so it can't be the directory of "
            "the VM: xcraft vm destroy deletes it whole. Give an empty --vm-dir"
        )
        raise typer.BadParameter(msg, param_hint="--vm-dir")
    accel = accel or vm.default_accel(project.arch)
    _check_host(project.arch, accel, new_disk=not (disk.exists() and disk2.exists()), bios=bios, disk_bus=disk_bus)
    if bios and (firmware_code or firmware_vars):
        msg = "--bios cannot be used with --firmware-code or --firmware-vars"
        raise typer.BadParameter(msg)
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
            _ended(proc, vm_dir, events, unattended=unattended, start=start)


@functools.wraps(boot_iso)
def boot(*args: object, **kwargs: object) -> None:
    """Run xcraft vm boot-iso, by its former name, with a warning."""
    warn("xcraft boot is xcraft vm boot-iso now, and will go away")
    boot_iso(*args, **kwargs)  # ty: ignore[invalid-argument-type]
