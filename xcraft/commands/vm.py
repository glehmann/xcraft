"""Control a persistent local VM without the launching terminal."""

from __future__ import annotations

import codecs
import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from pydantic import BaseModel
from rich.text import Text

from xcraft import display, process
from xcraft.commands import Arch, subcommand_defaults
from xcraft.machines import vm
from xcraft.project import Project, ProjectNotFoundError

if TYPE_CHECKING:
    from collections.abc import Generator

    from pydantic import JsonValue

app = typer.Typer(name="vm", help="Boot the installer in a local VM, then control it.", no_args_is_help=True)


VmDir = Annotated[
    Path | None, typer.Option("--vm-dir", help="VM session directory, even outside a project.", show_default=False)
]


@app.callback()
def options(ctx: typer.Context, arch: Arch = None, vm_dir: VmDir = None) -> None:  # noqa: ARG001, for the subcommands
    """Boot the installer in a local VM, then control it."""
    subcommand_defaults(ctx)


def _session(arch: str | None, vm_dir: Path | None) -> tuple[Path, vm.Session]:
    if vm_dir is None:
        project = Project.find(arch)
        vm_dir = project.state / "vm" / project.arch
    vm_dir = vm_dir.resolve()
    if not (path := vm_dir / "session.json").is_file():
        msg = f"no VM session in {vm_dir}: run xcraft vm boot-iso first"
        raise RuntimeError(msg)
    return vm_dir, vm.Session.model_validate_json(path.read_text())


def check_port(port: int | None) -> None:
    """Raise when the SSH `port` given is in use on localhost."""
    if port and not vm.port_free(port):
        msg = f"port {port} is in use on localhost: give another one, or none for the first free one from 2222"
        raise typer.BadParameter(msg, param_hint="--ssh-port")


def _session_options(root: Path, arch: str) -> str:
    """Return the options of xcraft vm selecting the session `root` of `arch`: none for the default one of the
    project.
    """
    try:
        project = Project.find(use=False)
    except ProjectNotFoundError:
        return f" --vm-dir {root}"
    if root == (project.state / "vm" / project.arch).resolve():
        return ""
    return f" --arch {arch}" if root == (project.state / "vm" / arch).resolve() else f" --vm-dir {root}"


def show(root: Path, session: vm.Session) -> None:
    """Show how to control the VM launched in `root`, and to log in."""
    process.log.debug("virtual disk: %s, VM session: %s", session.disk, root)
    options = _session_options(root, session.arch)
    display.console.print(Text.assemble("control: ", (f"xcraft vm{options} status", display.COMMAND)))
    if session.ssh_port:
        ssh = f"ssh -p {session.ssh_port} root@127.0.0.1"
        display.console.print(
            Text.assemble(
                "ssh, when enabled in the guest: ",
                (f"xcraft vm{options} ssh", display.COMMAND),
                ", or ",
                (ssh, display.COMMAND),
            )
        )


@app.command()
def start(
    memory: Annotated[int | None, typer.Option(min=512, help="VM memory in MiB, the session's by default.")] = None,
    cpus: Annotated[int | None, typer.Option(min=1, help="Number of virtual CPUs, the session's by default.")] = None,
    ssh_port: Annotated[
        int | None,
        typer.Option(
            min=0,
            max=65535,
            help="Localhost port forwarded to SSH in the VM: the session's by default, if free, or else the first free "
            "one from 2222. 0 disables it.",
            show_default=False,
        ),
    ] = None,
    headless: Annotated[
        bool, typer.Option("--headless", help="Disable the display window. Use xcraft vm for console access.")
    ] = False,
    foreground: Annotated[
        bool,
        typer.Option(
            "--foreground",
            help="Wait for QEMU to exit, stopping it on Ctrl-C or a panic on the serial console, rather than return "
            "once it runs.",
        ),
    ] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Start the VM again from its disk, without the ISO, like an installed host, with its firmware variables and the
    options of xcraft vm boot-iso, but those given. Return once QEMU runs: xcraft vm wait waits for the boot of the
    guest.
    """
    check_port(ssh_port)
    root, session = _session(arch, vm_dir)
    if not session.launch:
        msg = f"the VM of {root} was launched by an older xcraft, without its options: run xcraft vm boot-iso again"
        raise RuntimeError(msg)
    for disk in filter(None, (session.disk, session.disk2)):
        if not disk.is_file():
            msg = f"no virtual disk at {disk}"
            raise RuntimeError(msg)
    vm.check_stopped(root)
    vm.check_tools(session.launch.accel, new_disk=False, arch=session.launch.arch)
    launch = session.launch.model_copy(
        update={"memory": memory or session.launch.memory, "cpus": cpus or session.launch.cpus}
    )
    if ssh_port is None:
        ssh_port = session.ssh_port if not session.ssh_port or vm.port_free(session.ssh_port) else vm.free_port()
    cmd = vm.qemu_command(
        root, launch, disk=session.disk, disk2=session.disk2, iso=None, ssh_port=ssh_port, headless=headless
    )
    session = session.model_copy(update={"iso": None, "ssh_port": ssh_port, "command": cmd, "launch": launch})
    proc, _ = vm.launch(root, session)
    show(root, session)
    if foreground:
        vm.wait(proc, root)


# the options after the command are the guest's
@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True, "allow_interspersed_args": False}
)
def ssh(
    ctx: typer.Context,
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="Command to run in the VM, with its arguments and options: a login shell by default.",
            show_default=False,
        ),
    ] = None,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Log in as root in the running VM, or run a command in it, with ssh, exiting with its code: without checking its
    host key, as each installation changes it. See xcraft vm ssh-copy-id, not to type its password each time.
    """
    root, _ = _session(arch, vm_dir)
    port = vm.ssh_port(root)
    # Without a terminal, ssh cannot ask for the password: it then tries only the keys, rather than failing to ask
    # until sshd closes the connection, for too many authentication failures.
    batch = [] if _terminal() else ["-o", "BatchMode=yes"]
    result, errors = _ssh([*vm.ssh_options(port), *batch, vm.SSH_DESTINATION, *(command or []), *ctx.args])
    sys.stderr.write(errors)
    if batch and _REFUSED in errors:
        display.hint(
            "with no terminal, ssh cannot ask for the root password of the VM: give it with ",
            "sshpass -p PASSWORD xcraft vm ssh",
            ", or install your key with xcraft vm ssh-copy-id",
        )
    raise typer.Exit(result.returncode)


SSH_FAILED = 255
"""The exit code of ssh when it fails, rather than the command it runs."""

_REFUSED = "Permission denied"
"""The message of ssh when the VM refuses the login."""


def _ssh(
    args: list[str], *, capture: bool = False, env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run ssh with `args`, and return how it went, with its own messages, like a refused login: those it writes with
    -E, without those of the remote command, nor its message when the connection closes, which it writes on stderr.
    """
    with tempfile.NamedTemporaryFile("r", prefix="xcraft-ssh-", suffix=".log") as log:
        result = process.run(["ssh", "-E", log.name, *args], check=False, capture=capture, env=env)
        return result, log.read()


def _terminal() -> bool:
    """Return whether ssh can ask for a password: on the controlling terminal, which sshpass gives it, not on stdin."""
    try:
        Path("/dev/tty").open().close()
    except OSError:
        return False
    return True


@app.command("ssh-copy-id")
def ssh_copy_id(
    identity: Annotated[
        Path | None,
        typer.Option("--identity", "-i", help="Public key to install, rather than the one ssh-copy-id chooses."),
    ] = None,
    ask_password: Annotated[
        bool,
        typer.Option(
            "--ask-password",
            help="Let ssh ask for the root password, on the terminal or to sshpass, rather than give the one of the "
            "answer file, like after it changed.",
        ),
    ] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Install your SSH public key for root in the running VM: ssh, and xcraft repo --vm, then need no password, until
    the next installation, or the restoration of a snapshot taken before. Its host key is not checked, as each
    installation changes it.

    It logs in with the root password of the answer file of xcraft vm boot-iso --unattended, with the changes of
    --answer, when it gives it in clear, and lets ssh ask for it otherwise, or with --ask-password: on a terminal, which
    sshpass provides too. The keys are installed without logging in with each of them first, to skip those the VM has,
    like ssh-copy-id does by default: sshd penalizes the address of failed logins, 127.0.0.1, and would then close the
    connection asking for the password. Installing them again adds them again.
    """
    root, _ = _session(arch, vm_dir)
    keys = ["-i", str(identity)] if identity else []
    command = ["ssh-copy-id", "-f", *keys, *vm.ssh_options(vm.ssh_port(root)), vm.SSH_DESTINATION]
    if (password := None if ask_password else vm.root_password(root)) is None:
        if not _terminal():
            msg = "there is no terminal to ask for the root password of the VM"
            display.hint("give it with ", "sshpass -p PASSWORD xcraft vm ssh-copy-id --ask-password")
            raise RuntimeError(msg) from None
        process.run(command)
        return
    with _askpass(password) as env:
        if process.run(command, check=False, env=env).returncode:
            msg = "the VM refused the root password of its answer file, or could not be reached"
            display.hint(
                "if its password changed, give it with ", "sshpass -p PASSWORD xcraft vm ssh-copy-id --ask-password"
            )
            raise RuntimeError(msg)


@contextlib.contextmanager
def _askpass(password: str) -> Generator[dict[str, str]]:
    """Yield the environment in which ssh gives `password` when asked for one, rather than asking on a terminal."""
    with tempfile.TemporaryDirectory(prefix="xcraft-askpass-") as tmp:
        askpass = Path(tmp) / "askpass"
        askpass.write_text('#!/bin/sh\nprintf "%s\\n" "$XCRAFT_VM_PASSWORD"\n')
        askpass.chmod(0o700)
        yield {
            **os.environ,
            "SSH_ASKPASS": str(askpass),
            "SSH_ASKPASS_REQUIRE": "force",
            "XCRAFT_VM_PASSWORD": password,
        }


WAIT_INTERVAL = 2.0
"""The seconds between two tries of xcraft vm wait to reach the VM, or to see a new boot."""

_SAME_BOOT = 3
"""The exit code of the script of xcraft vm wait in the VM when it still runs the boot to skip."""

REBOOT_GRACE = 60.0
"""The seconds xcraft vm wait --reboot waits for the boot to skip to start going down, before failing."""


class _Waited(BaseModel):
    """What the last xcraft vm wait saw: the QEMU of the session, the boot of its guest, and the end of its serial
    console then.
    """

    pid: int
    boot: str
    serial: int


def _panicked(log: Path, start: int) -> bool:
    """Return whether the serial console `log` shows a panic of Linux or Xen after `start` bytes."""
    with contextlib.suppress(OSError), log.open("rb") as f:
        f.seek(start)
        return bool(vm.PANIC.search(f.read()))
    return False


def _check_panic(root: Path, session: vm.Session, waited: _Waited | None) -> None:
    """Raise when the serial console of the VM of `root` shows a panic after the one `waited` looked at, recording its
    end then: the next wait no longer reports it, like for the next boot.
    """
    log = root / "serial.log"
    if not _panicked(log, waited.serial if waited else 0):
        return
    serial = log.stat().st_size
    boot = waited.boot if waited else ""
    (root / "wait.json").write_text(_Waited(pid=session.pid, boot=boot, serial=serial).model_dump_json() + "\n")
    output = root / f"panic-{time.time_ns()}"
    vm.collect(root, output)
    msg = f"the VM panicked, as its serial console shows; diagnostics: {output}"
    raise RuntimeError(msg)


def _show_boot(values: dict[str, list[str]]) -> None:
    """Show the boot that xcraft vm wait saw finish, with the state of systemd, its time and the failed units."""
    display.console.print(
        Text.assemble(("boot ", "dim"), values["boot"][0], ("  state ", "dim"), (values["state"][0], "bold"))
    )
    for line in values["time"]:
        display.console.print(Text(line, "dim"))
    for unit in values["failed"]:
        display.console.print(Text(f"failed: {unit}", "red"))


def _boot_script(previous: str | None, timeout: int) -> str:
    """Return the script printing the ID of the boot of the VM, then the state of systemd: at once for the boot
    `previous`, or else once the boot finished, waiting for it at most `timeout` seconds, with its time and the failed
    units.
    """
    return f"""id=$(cat /proc/sys/kernel/random/boot_id)
echo "boot=$id"
[ "$id" = {shlex.quote(previous or "")} ] && echo "state=$(systemctl is-system-running)" && exit {_SAME_BOOT}
echo "state=$(timeout {timeout} systemctl is-system-running --wait)"
systemd-analyze time 2>/dev/null | head -n 1 | sed 's/^/time=/'
systemctl --failed --no-legend --plain | cut -d ' ' -f 1 | sed 's/^/failed=/'
"""


@app.command()
def wait(
    reboot: Annotated[
        bool,
        typer.Option(
            "--reboot",
            help="Wait for another boot than the one the last xcraft vm wait saw: after systemctl reboot, or the "
            "restoration of a snapshot, when ssh may still reach the system going down.",
        ),
    ] = False,
    timeout: Annotated[float, typer.Option(min=1, help="Maximum wait in seconds.")] = 900,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Wait for the boot of the running VM to finish: for ssh to reach it, then for systemd to finish starting the
    units of the boot, which on XCP-ng wait for xapi's initialization. Show the state of systemd, the time of the boot
    and the failed units, and exit with 0 when the state is running, 1 otherwise, like degraded when a unit failed.

    It logs in as root like xcraft vm ssh-copy-id: with the password of the answer file, or else the keys of ssh. Each
    wait records the ID of the boot in the session, for the next one with --reboot, which fails when that boot keeps
    running without going down for a minute. It fails once the serial console shows a panic of Linux or Xen, which the
    next wait no longer reports. On a panic, or a timeout, it collects the diagnostics, like the serial console, as
    xcraft vm console does.
    """
    root, session = _session(arch, vm_dir)
    deadline = time.monotonic() + timeout
    seen = root / "wait.json"
    waited = _Waited.model_validate_json(seen.read_text()) if seen.is_file() else None
    if waited and waited.pid != session.pid:  # of a previous QEMU, whose serial console was archived
        waited = waited.model_copy(update={"serial": 0})
    previous = waited.boot if reboot and waited else None
    log = root / "serial.log"
    unchanged = None  # since when the boot to skip runs without going down
    password = vm.root_password(root)
    auth = ["-o", "IdentitiesOnly=yes"] if password else ["-o", "BatchMode=yes"]
    options = ["-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3", *auth]
    with _askpass(password) if password else contextlib.nullcontext(None) as env:
        while (remaining := int(deadline - time.monotonic())) > 0:
            _check_panic(root, session, waited)
            args = [*vm.ssh_options(vm.ssh_port(root)), *options, vm.SSH_DESTINATION, _boot_script(previous, remaining)]
            result, errors = _ssh(args, capture=True, env=env)
            if _REFUSED in errors:
                display.hint("install your key with ", "xcraft vm ssh-copy-id")
                msg = "the VM refused the login as root: the password of the answer file, or the keys of ssh"
                raise RuntimeError(msg)
            lines = [line.partition("=") for line in result.stdout.splitlines()]
            values = {key: [value for k, _, value in lines if k == key] for key in ("boot", "state", "time", "failed")}
            if result.returncode == _SAME_BOOT and values["state"] != ["stopping"]:
                unchanged = unchanged or time.monotonic()
                if time.monotonic() - unchanged >= REBOOT_GRACE:
                    msg = f"the VM did not reboot: it still runs the boot {previous}, {' '.join(values['state'])}"
                    display.hint("without a reboot to wait for, run ", "xcraft vm wait", " without --reboot")
                    raise RuntimeError(msg)
            elif result.returncode == _SAME_BOOT:
                unchanged = None
            if result.returncode in {SSH_FAILED, _SAME_BOOT} or not any(values["state"]):
                time.sleep(WAIT_INTERVAL)
                continue
            _check_panic(root, session, waited)  # like Xen rebooting the host after its panic
            serial = log.stat().st_size if log.is_file() else 0
            seen.write_text(_Waited(pid=session.pid, boot=values["boot"][0], serial=serial).model_dump_json() + "\n")
            _show_boot(values)
            raise typer.Exit(0 if values["state"] == ["running"] else 1)
    output = root / f"timeout-{time.time_ns()}"
    vm.collect(root, output)
    msg = f"the VM did not finish booting in {timeout:g}s; diagnostics: {output}"
    raise RuntimeError(msg)


def _show_status(root: Path, session: vm.Session, qemu: JsonValue) -> None:
    """Show the state of the VM of `root`, with the answer of QEMU to query-status, None when stopped: whether it runs,
    what it boots, its machine and how to log in.
    """
    state = Text("stopped", "bold") if qemu is None else Text("running", "bold green")
    if isinstance(qemu, dict) and qemu.get("status") not in {None, "running"}:
        state.append(f" ({qemu['status']})", "yellow")  # like paused
    rows = [("state", state), ("session", Text(str(root)))]
    rows.append(("boots", Text(f"the ISO {session.iso}" if session.iso else f"the disk {session.disk}")))
    if launch := session.launch:
        firmware = "UEFI" if launch.ovmf else "BIOS"
        rows.append((
            "machine",
            Text(f"{launch.arch}, {launch.cpus} vCPUs, {launch.memory} MiB, {firmware}, {launch.accel}, "
                 f"disk on {vm.disk_bus(launch)}"),
        ))  # fmt: skip
    ssh = f"ssh -p {session.ssh_port} {vm.SSH_DESTINATION}" if session.ssh_port else ""
    rows.append(("ssh", Text(ssh, display.COMMAND) if ssh else Text("disabled")))
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        display.console.print(Text.assemble((f"{name:<{width}}  ", "dim"), value))


@app.command()
def status(
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the launch details and the status of QEMU as JSON.")
    ] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Show whether the VM runs, what it boots, its machine and how to log in, or its launch details and QEMU status
    as JSON.
    """
    root, session = _session(arch, vm_dir)
    qemu: JsonValue = None
    if vm.running(root):
        with vm.Monitor(root) as monitor:
            qemu = monitor.execute("query-status")
    if not json_output:
        _show_status(root, session, qemu)
        return
    state = session.model_dump(mode="json")
    state["directory"] = str(root)
    state["status"] = "stopped" if qemu is None else "running"
    if qemu is not None:
        state["qemu"] = qemu
    typer.echo(json.dumps(state, indent=2))


@app.command()
def stop(
    force: Annotated[
        bool,
        typer.Option(
            "--force", help="Stop QEMU at once, like pulling the power cord, rather than shut the guest down."
        ),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option(min=1, help="Seconds the guest has to shut down after the ACPI power button, before QEMU stops."),
    ] = 60,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Shut the guest down cleanly, with the ACPI power button, and wait for QEMU to exit then, retaining its disk,
    firmware variables, and logs. A guest which ignores the button, like the installer, GRUB or a hung system, has
    --timeout seconds: QEMU stops at once then, with a warning. --force stops QEMU at once.
    """
    root, _ = _session(arch, vm_dir)
    if not force and vm.running(root):
        with vm.Monitor(root) as monitor:
            monitor.execute("system_powerdown")
        deadline = time.monotonic() + timeout
        while vm.running(root) and time.monotonic() < deadline:
            time.sleep(1)
        if vm.running(root):
            display.warn(f"the guest did not shut down in {timeout:g}s after the ACPI power button: QEMU stops at once")
    _stopped(root)
    typer.echo("stopped")


def _stopped(root: Path) -> None:
    """Stop the QEMU of the session `root`, if it runs, and wait for it to exit."""
    if vm.running(root):
        with vm.Monitor(root) as monitor:
            monitor.execute("quit")
    for _ in range(100):
        if not vm.running(root):
            return
        time.sleep(0.1)
    msg = f"QEMU did not stop: see {root / 'qemu.log'}"
    raise RuntimeError(msg)


@app.command()
def destroy(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Without asking for confirmation.")] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Stop the VM, and delete its session directory, with its disk, firmware variables, and logs: the next xcraft vm
    boot-iso installs on a new disk. A disk given with --disk, out of the directory, is kept.
    """
    root, session = _session(arch, vm_dir)
    disk = session.disk
    if not yes:
        try:
            confirmed = typer.confirm(
                f"Delete the VM of {root}{', with its disk' if disk.is_relative_to(root) else ''}?"
            )
        except typer.Abort:
            if sys.stdin.isatty():  # interrupted
                raise
            # at the end of stdin, with no terminal to answer
            display.hint("delete it without confirmation with ", "xcraft vm destroy --yes")
            msg = f"nothing answered whether to delete the VM of {root}: it is kept"
            raise RuntimeError(msg) from None
        if not confirmed:
            raise typer.Abort
    with vm.held(root):  # no launch between the VM stopping and its directory going
        _stopped(root)
        shutil.rmtree(root)
    typer.echo(f"destroyed{'' if disk.is_relative_to(root) else f', keeping the disk {disk}'}")


@app.command()
def screenshot(
    output: Annotated[
        Path | None, typer.Argument(help="PNG destination. Defaults to screen.png in the VM directory.")
    ] = None,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Save the VM's graphical display as a PNG."""
    root, _ = _session(arch, vm_dir)
    output = (output or root / "screen.png").absolute()
    with vm.Monitor(root) as monitor:
        monitor.execute("screendump", {"filename": str(output), "format": "png"})
    typer.echo(output)


@app.command()
def text(
    value: Annotated[str, typer.Argument(help="Text to send.")],
    enter: Annotated[bool, typer.Option("--enter", help="Press Enter after the text.")] = False,
    escape: Annotated[
        bool, typer.Option("--escape", help=r"Decode backslash escapes such as \t, \r, and \x1b.")
    ] = False,
    physical: Annotated[bool, typer.Option("--physical", help="Type through the US-layout physical keyboard.")] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Send serial input, or type into a graphical diagnostic terminal with --physical."""
    root, _ = _session(arch, vm_dir)
    if escape:
        value = codecs.escape_decode(value.encode())[0].decode()
    if physical:
        with vm.Monitor(root) as monitor:
            vm.type_text(monitor, value + ("\n" if enter else ""))
    else:
        vm.send(root, (value + ("\r" if enter else "")).encode())


@app.command()
def key(
    keys: Annotated[list[str], typer.Argument(help="QEMU key codes, e.g. ctrl alt f2.")],
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Send a physical keyboard chord through QMP."""
    root, _ = _session(arch, vm_dir)
    with vm.Monitor(root) as monitor:
        vm.press(monitor, keys)


@app.command()
def console(
    wait: Annotated[str | None, typer.Option(help="Wait for this text on the rendered screen.")] = None,
    timeout: Annotated[float, typer.Option(min=0.1, help="Maximum wait in seconds.")] = 30,
    stable: Annotated[float, typer.Option(min=0, help="Required seconds without serial output.")] = 0.2,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Render the current 80x24 serial screen; optionally wait for text and output stability."""
    import pyte  # noqa: PLC0415, imported once needed, not at each start, like the completions'

    screen = pyte.Screen(80, 24)
    stream = pyte.ByteStream(screen)
    deadline = time.monotonic() + timeout
    changed = time.monotonic()
    root, _ = _session(arch, vm_dir)
    with (root / "serial.log").open("rb") as log:
        while True:
            if data := log.read():
                stream.feed(data)
                changed = time.monotonic()
            content = "\n".join(screen.display)
            if (wait is None or wait in content) and time.monotonic() - changed >= stable:
                typer.echo(content)
                return
            if time.monotonic() >= deadline:
                typer.echo(content)
                output = root / f"timeout-{time.time_ns()}"
                vm.collect(root, output)
                msg = f"console did not stabilize with {wait!r}; diagnostics: {output}"
                raise RuntimeError(msg)
            time.sleep(0.05)


@app.command()
def logs(
    output: Annotated[Path, typer.Argument(help="New directory for the diagnostics bundle.")],
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Collect serial/QEMU logs, launch details, and a screenshot. Guest files require guest access."""
    root, _ = _session(arch, vm_dir)
    output = output.absolute()
    vm.collect(root, output)
    typer.echo(output)
