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

app = typer.Typer(name="vm", no_args_is_help=True)


VmDir = Annotated[
    Path | None,
    typer.Option("--vm-dir", help="Select a VM session directory. Works outside a project.", show_default=False),
]

Headless = Annotated[
    bool,
    typer.Option("--headless", help="Run without a display window. Use xcraft vm console to see the serial console."),
]


@app.callback()
def options(ctx: typer.Context, arch: Arch = None, vm_dir: VmDir = None) -> None:  # noqa: ARG001, for the subcommands
    """Install, run and inspect XCP-ng in a local QEMU VM.

    Start with xcraft vm boot-iso. After installation, run xcraft vm start to boot from disk, then xcraft vm wait to
    check the guest.
    """
    subcommand_defaults(ctx)


def _session(arch: str | None, vm_dir: Path | None) -> tuple[Path, vm.Session]:
    if vm_dir is None:
        project = Project.find(arch)
        vm_dir = project.state / "vm" / project.arch
    vm_dir = vm_dir.resolve()
    if not (path := vm_dir / "session.json").is_file():
        msg = (
            f"No saved VM session in {vm_dir}\nCheck the session path. To create a session, use xcraft vm boot-iso "
            "with the same session options. Installation can overwrite the disk."
        )
        raise RuntimeError(msg)
    return vm_dir, vm.Session.model_validate_json(path.read_text())


def check_port(port: int | None) -> None:
    """Raise when the SSH `port` given is in use on localhost."""
    if port and not vm.port_free(port):
        msg = f"Local port {port} is in use. Choose another port or omit --ssh-port to use the default."
        raise typer.BadParameter(msg, param_hint="--ssh-port")


def session_options(root: Path, arch: str) -> str:
    """Return the options of xcraft vm selecting the session `root` of `arch`: none for the default one of the
    project.
    """
    try:
        project = Project.find(use=False)
    except ProjectNotFoundError:
        return f" --vm-dir {shlex.quote(str(root))}"
    if root == (project.state / "vm" / project.arch).resolve():
        return ""
    return (
        f" --arch {shlex.quote(arch)}"
        if root == (project.state / "vm" / arch).resolve()
        else f" --vm-dir {shlex.quote(str(root))}"
    )


def show(root: Path, session: vm.Session) -> None:
    """Show how to control the VM launched in `root`, and to log in."""
    process.log.debug("virtual disk: %s, VM session: %s", session.disk, root)
    options = session_options(root, session.arch)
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
    memory: Annotated[int | None, typer.Option(min=512, help="Override the saved memory size in MiB.")] = None,
    cpus: Annotated[int | None, typer.Option(min=1, help="Override the saved virtual CPU count.")] = None,
    ssh_port: Annotated[
        int | None,
        typer.Option(
            min=0,
            max=65535,
            help="Forward this localhost port to SSH. Reuse the saved port if free, otherwise choose a free port "
            "from 2222. Use 0 to disable forwarding. Disabled forwarding stays disabled by default.",
            show_default=False,
        ),
    ] = None,
    headless: Headless = False,
    foreground: Annotated[
        bool,
        typer.Option(
            "--foreground",
            help="Wait for QEMU to exit. Stop it on Ctrl-C or a panic on the serial console.",
        ),
    ] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Boot the VM from its installed disk.

    xcraft removes the ISO from the boot configuration and reuses the saved firmware variables, memory, CPU count
    and SSH port. Specify --headless again to hide the window. By default, the command returns when QEMU starts. Run
    xcraft vm wait to check whether the guest finished booting.
    """
    check_port(ssh_port)
    root, session = _session(arch, vm_dir)
    if not session.launch:
        msg = (
            f"The VM in {root} was created by an older xcraft that did not save its launch settings. "
            "Installation can overwrite the disk. To reinstall, run "
            f"xcraft vm{session_options(root, session.arch)} boot-iso"
        )
        raise RuntimeError(msg)
    for disk in filter(None, (session.disk, session.disk2)):
        if not disk.is_file():
            msg = f"Virtual disk not found: {disk}"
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
            help="Guest command and arguments. Options after the guest command go to the guest. Omit the command "
            "to start a login shell.",
            show_default=False,
        ),
    ] = None,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Open a root shell in the VM or run a command over SSH.

    xcraft returns the SSH exit status. It skips host key verification because reinstalling the guest changes its
    key. To install your public key, run xcraft vm ssh-copy-id.
    """
    root, session = _session(arch, vm_dir)
    port = vm.ssh_port(root)
    # Without a terminal, ssh cannot ask for the password: it then tries only the keys, rather than failing to ask
    # until sshd closes the connection, for too many authentication failures.
    batch = [] if _terminal() else ["-o", "BatchMode=yes"]
    result, errors = _ssh([*vm.ssh_options(port), *batch, vm.SSH_DESTINATION, *(command or []), *ctx.args])
    sys.stderr.write(errors)
    if batch and _REFUSED in errors:
        display.hint(
            "Without a terminal, SSH cannot prompt for the root password. To install your key, set $SSHPASS and run ",
            f"sshpass -e xcraft vm{session_options(root, session.arch)} ssh-copy-id --ask-password",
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
        typer.Option("--identity", "-i", help="Install this public key instead of the default chosen by ssh-copy-id."),
    ] = None,
    ask_password: Annotated[
        bool,
        typer.Option(
            "--ask-password",
            help="Prompt for the root password even if the answer file contains one. Without a terminal, use "
            "sshpass -e with $SSHPASS.",
        ),
    ] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Install your SSH public key for root in the VM.

    Use this to enable passwordless access for xcraft vm ssh and xcraft repo --vm. Reinstalling the guest or
    restoring an earlier snapshot can remove the key.

    xcraft skips host key verification. It uses a plaintext root password from the answer file used by xcraft vm
    boot-iso --unattended, including --answer edits, if available. Otherwise, SSH prompts for the password on a
    terminal. xcraft skips trial logins with each key to avoid SSH lockouts. Repeating this command can add
    duplicate keys. Without a terminal, set $SSHPASS to the root password and prefix the command with sshpass -e.
    Keep the same session options and --identity if specified.
    """
    root, session = _session(arch, vm_dir)
    keys = ["-i", str(identity)] if identity else []

    def password_hint() -> None:
        retry = f"xcraft vm{session_options(root, session.arch)} ssh-copy-id --ask-password"
        if identity:
            retry += f" --identity {shlex.quote(str(identity))}"
        display.hint("Set $SSHPASS to the VM's root password and run ", f"sshpass -e {retry}")

    command = ["ssh-copy-id", "-f", *keys, *vm.ssh_options(vm.ssh_port(root)), vm.SSH_DESTINATION]
    if (password := None if ask_password else vm.root_password(root)) is None:
        if not _terminal():
            msg = "SSH needs a terminal to ask for the VM's root password."
            password_hint()
            raise RuntimeError(msg)
        process.run(command)
        return
    with _askpass(password) as env:
        if process.run(command, check=False, env=env).returncode:
            msg = (
                "Could not log in with the answer file password. The VM may be unreachable or the password may "
                "have changed."
            )
            password_hint()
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


def _check_panic(root: Path, session: vm.Session, waited: _Waited | None) -> None:
    """Raise when the serial console of the VM of `root` shows a panic after the one `waited` looked at, recording its
    end then: the next wait no longer reports it, like for the next boot.
    """
    log, start = root / "serial.log", waited.serial if waited else 0
    data = log.read_bytes()[start:] if log.is_file() else b""
    if not vm.PANIC.search(data):
        return
    seen = _Waited(pid=session.pid, boot=waited.boot if waited else "", serial=start + len(data))
    (root / "wait.json").write_text(seen.model_dump_json() + "\n")
    output = root / f"panic-{time.time_ns()}"
    vm.collect(root, output)
    msg = f"The serial console reported a VM panic. Diagnostics: {output}"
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
            help="Wait for a different boot ID from the last one recorded by xcraft vm wait. Fail if the previous "
            "boot stays up for a minute.",
        ),
    ] = False,
    timeout: Annotated[float, typer.Option(min=1, help="Limit the wait in seconds.")] = 900,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Wait for SSH and systemd to finish starting in the VM.

    xcraft connects as root using the answer file password or SSH keys. On XCP-ng, the boot units wait for xapi to
    initialize. xcraft shows the systemd state, boot time and failed units. Exit status is 0 for running and 1 for
    other states, including degraded.

    xcraft records the boot ID for the next --reboot check. A timeout or a Linux or Xen panic on the serial console
    fails the check and triggers diagnostic collection. The next check skips previously reported panics.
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
                display.hint("Install your key with ", f"xcraft vm{session_options(root, session.arch)} ssh-copy-id")
                msg = "The VM refused root login with the answer file password or SSH keys."
                raise RuntimeError(msg)
            lines = [line.partition("=") for line in result.stdout.splitlines()]
            values = {key: [value for k, _, value in lines if k == key] for key in ("boot", "state", "time", "failed")}
            if result.returncode == _SAME_BOOT and values["state"] != ["stopping"]:
                unchanged = unchanged or time.monotonic()
                if time.monotonic() - unchanged >= REBOOT_GRACE:
                    msg = f"The VM is still on boot {previous}. State: {' '.join(values['state'])}."
                    display.hint(
                        "If you don't expect a reboot, omit --reboot and run ",
                        f"xcraft vm{session_options(root, session.arch)} wait",
                    )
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
    msg = f"The VM did not finish booting within {timeout:g}s. Diagnostics: {output}"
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
    json_output: Annotated[bool, typer.Option("--json", help="Print launch details and QEMU status as JSON.")] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Show the VM state, boot device, hardware and SSH command."""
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
        typer.Option("--force", help="Stop QEMU immediately. Unsaved guest data may be lost."),
    ] = False,
    timeout: Annotated[
        float,
        typer.Option(min=1, help="Allow this many seconds for a clean shutdown before forcing QEMU to stop."),
    ] = 60,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Shut down the VM and keep its disks, settings and logs.

    xcraft sends the ACPI power button event. If the guest ignores it, xcraft warns and stops QEMU when the timeout
    expires.
    """
    root, _ = _session(arch, vm_dir)
    if not force and vm.running(root):
        with vm.Monitor(root) as monitor:
            monitor.execute("system_powerdown")
        deadline = time.monotonic() + timeout
        while vm.running(root) and time.monotonic() < deadline:
            time.sleep(1)
        if vm.running(root):
            display.warn(
                f"The guest did not shut down within {timeout:g}s of the ACPI power button event. Stopping QEMU now."
            )
    vm.stop(root)
    typer.echo("stopped")


@app.command()
def destroy(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the deletion prompt.")] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Stop the VM and delete its entire session directory.

    This deletes disks, firmware variables and logs inside the directory. A disk specified with --disk outside the
    directory is preserved.
    """
    root, session = _session(arch, vm_dir)
    disk = session.disk
    if not yes:
        try:
            prompt = (
                f"Stop the VM and delete the entire session directory {root}, including all disks and logs inside it?"
            )
            if not disk.is_relative_to(root):
                prompt += f" The disk at {disk} will be kept."
            confirmed = typer.confirm(prompt)
        except typer.Abort:
            if sys.stdin.isatty():  # interrupted
                raise
            # at the end of stdin, with no terminal to answer
            display.hint(
                "To delete this session without confirmation, run ",
                f"xcraft vm{session_options(root, session.arch)} destroy --yes",
            )
            msg = f"No confirmation received. Kept the VM in {root}"
            raise RuntimeError(msg) from None
        if not confirmed:
            raise typer.Abort
    with vm.held(root):  # no launch between the VM stopping and its directory going
        vm.stop(root)
        shutil.rmtree(root)
    typer.echo("Deleted the VM session." + ("" if disk.is_relative_to(root) else f" Kept the disk at {disk}"))


@app.command()
def screenshot(
    output: Annotated[
        Path | None, typer.Argument(help="Destination path. Defaults to screen.png in the VM directory.")
    ] = None,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Save the VM display as a PNG image."""
    root, _ = _session(arch, vm_dir)
    output = (output or root / "screen.png").absolute()
    with vm.Monitor(root) as monitor:
        monitor.execute("screendump", {"filename": str(output), "format": "png"})
    typer.echo(output)


@app.command()
def text(
    value: Annotated[str, typer.Argument(help="Text to send.")],
    enter: Annotated[bool, typer.Option("--enter", help="Press Enter after the text.")] = False,
    escape: Annotated[bool, typer.Option("--escape", help="Interpret escapes such as \\t, \\r and \\x1b.")] = False,
    physical: Annotated[
        bool, typer.Option("--physical", help="Type using the virtual keyboard with a US layout.")
    ] = False,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Send text to the VM's serial console or virtual keyboard."""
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
    keys: Annotated[list[str], typer.Argument(help="QEMU key codes, for example ctrl alt f2.")],
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Send a physical key combination to the VM through QMP."""
    root, _ = _session(arch, vm_dir)
    with vm.Monitor(root) as monitor:
        vm.press(monitor, keys)


@app.command()
def console(
    wait: Annotated[str | None, typer.Option(help="Wait for this text to appear on screen.")] = None,
    timeout: Annotated[float, typer.Option(min=0.1, help="Limit the wait in seconds.")] = 30,
    stable: Annotated[
        float, typer.Option(min=0, help="Wait for this many seconds without serial output before printing the screen.")
    ] = 0.2,
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Show the VM's 80x24 serial console, optionally waiting for text or a pause in output."""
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
                msg = (
                    f"The serial console did not become idle within {timeout:g}s."
                    if wait is None
                    else f"Timed out after {timeout:g}s waiting for {wait!r} and {stable:g}s without serial output."
                )
                msg += f"\nDiagnostics: {output}"
                raise RuntimeError(msg)
            time.sleep(0.05)


@app.command()
def logs(
    output: Annotated[Path, typer.Argument(help="New directory for the diagnostics.")],
    arch: Arch = None,
    vm_dir: VmDir = None,
) -> None:
    """Collect VM logs and launch details.

    xcraft copies available session, serial, QEMU and installer logs. If QEMU is running, it also saves the VM
    status and a screenshot. Guest files require guest access.
    """
    root, _ = _session(arch, vm_dir)
    output = output.absolute()
    vm.collect(root, output)
    typer.echo(output)
