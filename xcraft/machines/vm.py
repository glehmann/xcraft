"""Persistent local QEMU sessions, their control transports, and the unattended installations of xcraft vm boot-iso."""

from __future__ import annotations

import contextlib
import fcntl
import functools
import json
import os
import re
import select
import shlex
import shutil
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, Field, JsonValue

from xcraft import process
from xcraft.project import write_atomically

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from types import TracebackType

    from xcraft.project import Project


DiskBus = Literal["sata", "scsi", "nvme"]
DISK_BUSES: dict[DiskBus, tuple[str, str]] = {
    "sata": ("ide-hd,drive=disk,bus=ide.0", "ide-hd,drive=disk2,bus=ide.1"),
    "scsi": ("scsi-hd,drive=disk,bus=scsi.0", "scsi-hd,drive=disk2,bus=scsi.0"),
    "nvme": ("nvme,drive=disk,serial=xcraft", "nvme,drive=disk2,serial=xcraft2"),
}
"""The QEMU devices of the first and second disks by controller: SATA by default on x86, whose q35 has no SCSI
controller, virtio-scsi by default on aarch64, whose virt machine has no SATA, and NVMe on both, a controller by disk.
The CD-ROM takes the port 2 of SATA."""

PRIMARY_DISKS: dict[DiskBus, str] = {
    "sata": "/dev/disk/by-id/ata-QEMU_HARDDISK_QM00001",
    "scsi": "/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_disk",
    "nvme": "/dev/disk/by-id/nvme-QEMU_NVMe_Ctrl_xcraft",
}
"""The first disk in the guest by controller, named by a link which does not depend on the order the kernel finds the
disks in, unlike sda or nvme0n1: from the serial QEMU gives the port 0 of SATA, the name of the drive with SCSI, and
the serial of the controller with NVMe."""


class Launch(BaseModel):
    """The options of the VM xcraft vm boot-iso launched, for xcraft vm start to start it again from its disk."""

    name: str
    memory: int
    cpus: int
    accel: str
    ovmf: tuple[Path, Path] | None
    """The UEFI firmware, its code and the template of its variables, or None for the BIOS, on x86 only."""
    qemu_args: list[str]
    arch: str = "x86_64_v2"
    """The RPM architecture of the VM: x86_64_v2 for the sessions of the versions before aarch64."""
    disk_bus: DiskBus | None = None


def disk_bus(launch: Launch) -> DiskBus:
    """Return the controller of the disk of the VM `launch`: its own, or the default of its architecture."""
    return launch.disk_bus or default_disk_bus(launch.arch)


def default_disk_bus(arch: str) -> DiskBus:
    """Return the controller of the disks by default on `arch`."""
    return "scsi" if qemu_arch(arch) == "aarch64" else "sata"


class Reply(BaseModel):
    """A QMP response; asynchronous events have neither result nor error."""

    result: JsonValue = Field(default=None, alias="return")
    error: dict[str, JsonValue] | None = None


class _EventData(BaseModel):
    reason: str | None = None


class _Event(BaseModel):
    """An asynchronous event of QMP, like SHUTDOWN, or a reply to a command, without one."""

    event: str = ""
    data: _EventData = _EventData()


def connect(path: Path) -> socket.socket:
    """Return a connection to the socket at `path`, even longer than Unix sockets allow, through /proc on Linux."""
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(10)
    try:
        if len(os.fsencode(path)) < 104:  # noqa: PLR2004, the limit of a Unix socket address
            client.connect(str(path))
        else:
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                client.connect(f"/proc/self/fd/{fd}/{path.name}")
            finally:
                os.close(fd)
    except BaseException:
        client.close()
        raise
    return client


class Monitor:
    """A short-lived QMP connection, independent of the launching process: to the monitor of the commands, qmp.sock, or
    of the events, events.sock.
    """

    def __init__(self, directory: Path, name: str = "qmp.sock") -> None:
        """Connect and negotiate QMP capabilities."""
        self.client = connect(directory / name)
        self.stream = self.client.makefile("rw", encoding="utf-8")
        with contextlib.ExitStack() as opened:
            opened.push(self)  # closed, unless negotiated
            if "QMP" not in json.loads(self.stream.readline() or "{}"):  # empty when QEMU exits
                msg = "not a QMP monitor"
                raise RuntimeError(msg)
            self.execute("qmp_capabilities")
            opened.pop_all()

    def __enter__(self) -> Self:
        """Keep the connection open for a group of commands."""
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Close the stream and socket."""
        self.stream.close()
        self.client.close()

    def execute(self, command: str, arguments: dict[str, JsonValue] | None = None) -> JsonValue:
        """Execute a QMP command, skipping asynchronous notifications."""
        self.stream.write(json.dumps({"execute": command, "arguments": arguments or {}}) + "\n")
        self.stream.flush()
        while line := self.stream.readline():
            reply = Reply.model_validate_json(line)
            if reply.error:
                raise RuntimeError(str(reply.error.get("desc", reply.error)))
            if "result" in reply.model_fields_set:
                return reply.result
        msg = "QEMU closed its monitor"
        raise RuntimeError(msg)


def running(directory: Path) -> bool:
    """Return whether QEMU runs in `directory`: its monitor answers, rather than a PID maybe of another process now, or
    does not answer in time, serving another command.
    """
    try:
        with Monitor(directory) as monitor:
            monitor.execute("query-status")
    except TimeoutError:
        return True
    except (OSError, RuntimeError, ValueError):  # ValueError: like the greeting of a QEMU exiting, empty
        return False
    return True


def _failure(directory: Path) -> str:
    """Return why QEMU failed, from the end of its log."""
    lines = (directory / "qemu.log").read_text(errors="replace").strip().splitlines()
    return f": {lines[-1]}" if lines else f": see {directory / 'qemu.log'}"


def _launched(directory: Path, session: Session) -> tuple[subprocess.Popen[bytes], Monitor | None]:
    for name in ("qmp.sock", "events.sock"):
        (directory / name).unlink(missing_ok=True)
    fifo = directory / "serial.in"
    fifo.unlink(missing_ok=True)
    os.mkfifo(fifo, 0o600)
    for name in ("serial.log", "qemu.log", INSTALL_LOG):
        path = directory / name
        if path.exists():
            path.rename(path.with_name(f"{name}.{time.time_ns()}"))
    # QEMU retains both ends on stdin, so disconnecting a writer never sends EOF.
    fd = os.open(fifo, os.O_RDWR)
    try:
        with (directory / "qemu.log").open("wb") as errors, (directory / "serial.log").open("wb") as output:
            proc = subprocess.Popen(
                session.command,
                cwd=directory,
                stdin=fd,
                stdout=output,
                stderr=errors,
                start_new_session=True,
            )
    finally:
        os.close(fd)
    session.pid = proc.pid
    try:
        write_atomically(directory / "session.json", session.model_dump_json(indent=2) + "\n")
        return proc, _started(proc, directory, events=_EVENTS in session.command)
    except BaseException:
        proc.terminate()
        proc.wait(timeout=10)
        raise


def _started(proc: subprocess.Popen[bytes], directory: Path, *, events: bool) -> Monitor | None:
    """Wait for the monitor of QEMU, and return the connection to its monitor of the events with `events`."""
    monitor = None
    with contextlib.ExitStack() as opened:  # the monitor closed, unless returned
        for _ in range(200):
            if proc.poll() is not None:
                if proc.returncode:
                    msg = f"QEMU exited with {proc.returncode}{_failure(directory)}"
                    raise RuntimeError(msg)
                break
            if events and not monitor:
                with contextlib.suppress(FileNotFoundError, ConnectionRefusedError):  # not listening yet
                    monitor = opened.enter_context(Monitor(directory, "events.sock"))
            if (monitor or not events) and running(directory):
                break
            time.sleep(0.05)
        else:
            msg = f"QEMU did not open its monitor: see {directory / 'qemu.log'}"
            raise RuntimeError(msg)
        opened.pop_all()
    return monitor


class Session(BaseModel):
    """The launch details retained after the launching CLI exits."""

    pid: int
    arch: str
    disk: Path
    disk2: Path | None = None
    """The second disk, blank for the tests needing one: None for the sessions of the versions before it."""
    iso: Path | None
    ssh_port: int
    command: list[str]
    launch: Launch | None = None  # None: launched by an xcraft without xcraft vm start


SSH_DESTINATION = "root@127.0.0.1"
"""Where ssh reaches the VM, on its SSH port of localhost."""


def ssh_options(port: int) -> list[str]:
    """Return the options of ssh reaching the VM on `port` of localhost, without checking its host key, which each
    installation changes on the same port.
    """
    return [
        "-p",
        str(port),
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
    ]


def ssh_port(directory: Path) -> int:
    """Return the SSH port of the VM running in `directory`, failing when it does not run, or has none."""
    if not (directory / "session.json").is_file() or not running(directory):
        msg = f"no VM running in {directory}: run xcraft vm boot-iso, or xcraft vm start"
        raise RuntimeError(msg)
    if not (port := Session.model_validate_json((directory / "session.json").read_text()).ssh_port):
        msg = f"the VM of {directory} has no SSH port"
        raise RuntimeError(msg)
    return port


_FIRMWARES = {
    "x86_64": [
        ("/usr/share/edk2/ovmf", "OVMF_CODE.fd", "OVMF_VARS.fd"),
        ("/usr/share/OVMF", "OVMF_CODE_4M.fd", "OVMF_VARS_4M.fd"),
        ("/usr/share/OVMF", "OVMF_CODE.fd", "OVMF_VARS.fd"),
        ("/usr/share/edk2/x64", "OVMF_CODE.4m.fd", "OVMF_VARS.4m.fd"),
    ],
    # the images of the flash of the virt machine, of 64 MiB: Fedora's edk2-aarch64, Debian's qemu-efi-aarch64
    "aarch64": [
        ("/usr/share/edk2/aarch64", "QEMU_EFI-pflash.raw", "vars-template-pflash.raw"),
        ("/usr/share/AAVMF", "AAVMF_CODE.fd", "AAVMF_VARS.fd"),
    ],
}
"""The UEFI firmwares of QEMU the distributions install, by architecture: the code, and the variables template."""


def qemu_arch(arch: str) -> str:
    """Return the QEMU architecture of the RPM architecture `arch`, like x86_64 for x86_64_v2."""
    return arch.removesuffix("_v2")


def _kernel_el2() -> bool:
    """Return whether the KVM of the kernel gives its guests EL2: with nested virtualization."""
    try:
        fd = os.open("/dev/kvm", os.O_RDWR)
    except OSError:
        return False
    try:
        return fcntl.ioctl(fd, 0xAE03, 240) > 0  # KVM_CHECK_EXTENSION of KVM_CAP_ARM_EL2
    finally:
        os.close(fd)


def _qemu_version(arch: str) -> tuple[int, int]:
    """Return the major and minor version of the QEMU of `arch`, (0, 0) when it is not installed."""
    if not (qemu := shutil.which(f"qemu-system-{qemu_arch(arch)}")):
        return 0, 0
    output = subprocess.run([qemu, "--version"], check=False, capture_output=True, text=True).stdout
    found = re.search(r"version (\d+)\.(\d+)", output)
    return (int(found[1]), int(found[2])) if found else (0, 0)


def _kvm_el2() -> bool:
    """Return whether KVM gives the aarch64 VMs EL2, where Xen runs: with the nested virtualization of the kernel, and
    QEMU 10.1 or later.
    """
    return _kernel_el2() and _qemu_version("aarch64") >= (10, 1)


def default_accel(arch: str) -> str:
    """Return the accelerator of the VMs of `arch` by default: KVM when it can run them, software emulation
    otherwise.
    """
    native = qemu_arch(arch) == os.uname().machine
    return "kvm" if native and (qemu_arch(arch) != "aarch64" or _kvm_el2()) else "tcg"


def firmware(code: Path | None, template: Path | None, arch: str = "x86_64_v2") -> tuple[Path, Path]:
    """Return the UEFI firmware of the VMs of `arch`, its code and variables template: those given, or those
    installed.
    """
    if bool(code) != bool(template):
        msg = "--firmware-code and --firmware-vars must be supplied together"
        raise RuntimeError(msg)
    if code and template:
        if not (code.is_file() and template.is_file()):
            msg = "OVMF firmware code and variables template must both be files"
            raise RuntimeError(msg)
        return code.absolute(), template.absolute()
    for directory, code_name, vars_name in _FIRMWARES.get(qemu_arch(arch), []):
        code, template = Path(directory) / code_name, Path(directory) / vars_name
        if code.is_file() and template.is_file():
            return code, template
    name = "AAVMF (edk2-aarch64)" if qemu_arch(arch) == "aarch64" else "OVMF"
    msg = f"{name} is not installed: install it or supply --firmware-code and --firmware-vars"
    raise RuntimeError(msg)


def check_tools(accel: str, *, new_disk: bool, arch: str = "x86_64_v2") -> None:
    """Raise when KVM cannot run the VM with `accel` kvm, or when the QEMU of `arch`, or qemu-img for a `new_disk`, is
    not installed.
    """
    if accel == "kvm" and qemu_arch(arch) != (host := os.uname().machine):
        msg = f"KVM only runs the VMs of the architecture of the host, {host}: use --accel tcg"
        raise RuntimeError(msg)
    if accel == "kvm" and not os.access("/dev/kvm", os.R_OK | os.W_OK):
        msg = "KVM is not accessible: enable it and grant access to /dev/kvm, or use --accel tcg"
        raise RuntimeError(msg)
    if accel == "kvm" and qemu_arch(arch) == "aarch64" and not _kvm_el2():
        msg = (
            "KVM does not give the VMs EL2, which Xen runs at: it needs QEMU 10.1 or later, and the host booted with"
            " kvm-arm.mode=nested, on a CPU with nested virtualization; or use --accel tcg"
        )
        raise RuntimeError(msg)
    for tool in [f"qemu-system-{qemu_arch(arch)}", *(["qemu-img"] if new_disk else [])]:
        if not shutil.which(tool):
            msg = f"{tool} is not installed: install QEMU to run the VM"
            raise RuntimeError(msg)


def check_stopped(directory: Path) -> None:
    """Refuse to replace a live session's endpoints or launch details."""
    if running(directory):
        msg = f"a VM is already running in {directory}: use xcraft vm to control it"
        raise RuntimeError(msg)


@contextlib.contextmanager
def held(directory: Path) -> Generator[None]:
    """Hold the session `directory` for one command at a time to launch or destroy its VM, raising when another does."""
    with (directory / "launch.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            msg = f"another command is launching a VM in {directory}, or destroying it"
            raise RuntimeError(msg) from None
        yield


def launch(directory: Path, session: Session) -> tuple[subprocess.Popen[bytes], Monitor | None]:
    """Launch QEMU, keeping the previous transcripts, and return it with the connection to its monitor of the events, if
    any: QEMU waits for it before starting the guest, so that no event is missed. Another launch in `directory` would
    replace the sockets of the first, leaving it out of reach.
    """
    with held(directory):
        check_stopped(directory)
        return _launched(directory, session)


def answered(text: str, answers: list[str]) -> str:
    """Return the answer file `text` with the `answers`: NAME=VALUE sets the text of the element NAME, NAME.ATTR=VALUE
    an attribute of it, each added when missing, and .ATTR=VALUE an attribute of the installation. Raise ValueError
    otherwise.
    """
    root = ET.fromstring(text, ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))  # noqa: S314, the project's
    for answer in answers:
        if not (match := re.fullmatch(r"([A-Za-z][\w-]*)?(?:\.([A-Za-z][\w-]*))?=(.*)", answer, re.DOTALL)):
            msg = f"{answer}: not NAME=VALUE nor NAME.ATTR=VALUE"
            raise ValueError(msg)
        name, attribute, value = match.groups()
        if not name and not attribute:
            msg = f"{answer}: not NAME=VALUE nor NAME.ATTR=VALUE"
            raise ValueError(msg)
        element = root.find(name) if name else root
        if element is None:
            element = ET.SubElement(root, name)
        if attribute:
            element.set(attribute, value)
        else:
            element.text = value
    ET.indent(root)
    # what is before the element of the installation as it is, like the declaration and the comments
    prolog = re.match(r"(?:\s|<\?.*?\?>|<!--.*?-->)*", text, re.DOTALL)
    return (prolog[0] if prolog else "") + ET.tostring(root, encoding="unicode") + "\n"


def answer_file(project: Project, answers: list[str]) -> str:
    """Return the answer file of [iso] unattended with the `answers`, or raise RuntimeError when the project has none
    that parses, and ValueError on a wrong answer.
    """
    if not project.config.iso.unattended:
        msg = "no unattended answer file in [iso] of xcraft.toml"
        raise RuntimeError(msg)
    if not (path := project.root / project.config.iso.unattended).is_file():
        msg = f"no answer file {path}, the unattended one of [iso] of xcraft.toml"
        raise RuntimeError(msg)
    try:
        return answered(path.read_text(), answers)
    except ET.ParseError as e:
        msg = f"{path}: {e}"
        raise RuntimeError(msg) from e


INSTALL_LOG = "install.log"
"""The log of the installer of xcraft vm boot-iso --unattended, in the session."""
LOG_CONSOLE = "hvc1"
"""The virtio console of the installer's log in dom0, after Xen's hvc0: a terminal, written as a stream where the
installer rotates its files, which a port of virtio-serial would not be."""

ANSWER_URL = "http://10.0.2.100/unattended.xml"
"""Where the installer gets the answer file of xcraft vm boot-iso --unattended: an address of the user network of QEMU,
which answers with it."""


def answer_response(directory: Path, text: str) -> Path:
    """Write the HTTP response giving the answer file `text` in the session `directory`, and return it. The answer file
    is kept there too, for its root password, see root_password().
    """
    body = text.encode()
    (directory / "unattended.xml").write_bytes(body)
    head = f"HTTP/1.0 200 OK\r\nContent-Type: application/xml\r\nContent-Length: {len(body)}\r\n\r\n"
    (response := directory / "unattended.http").write_bytes(head.encode() + body)  # before QEMU starts
    return response


def withdraw_answer(directory: Path) -> None:
    """Make QEMU answer the requests of the answer file in the session `directory` with an error: the installed system
    must not get it, with its root password. QEMU reads the response again at each request.
    """
    if (response := directory / "unattended.http").is_file():
        write_atomically(response, "HTTP/1.0 404 Not Found\r\nContent-Length: 0\r\n\r\n")


def root_password(directory: Path) -> str | None:
    """Return the root password of the unattended installation of `directory`, when its answer file gives it in
    clear.
    """
    if (answer := directory / "unattended.xml").is_file():
        text = answer.read_bytes()
    elif (response := directory / "unattended.http").is_file():  # of a session of an older xcraft, still served
        text = response.read_bytes().partition(b"\r\n\r\n")[2]
    else:
        return None
    try:
        root = ET.fromstring(text)  # noqa: S314, written by answer_response()
    except ET.ParseError:
        return None
    if (element := root.find("root-password")) is None or element.get("type", "plaintext") != "plaintext":
        return None
    return element.text or None


HOST = "10.0.2.2"
"""The address of the host in the user network of QEMU, where the guests reach its loopback."""


class _Handler(SimpleHTTPRequestHandler):
    """The files of a directory, its requests logged as debug messages rather than on stderr."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002, like the base class
        process.log.debug(f"served to the VM: {format}", *args)


def served_directory(directory: Path) -> ThreadingHTTPServer:
    """Return the HTTP server of the files of `directory`, on a free port of the loopback, in a thread until shut down:
    for the guests, at http://10.0.2.2:<port>/, see HOST.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Handler, directory=str(directory)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


_CD = "cd"
"""The CD-ROM drive of the ISO, which boot_disk() ejects."""

_EVENTS = "unix:events.sock,server=on,wait=on"
"""The monitor of the events of QEMU, which waits for its connection before starting the guest."""


def qemu_command(
    directory: Path,
    launch: Launch,
    *,
    disk: Path,
    disk2: Path | None = None,
    iso: Path | None,
    ssh_port: int,
    headless: bool,
    events: bool = False,
    answer: Path | None = None,
    paused: bool = False,
) -> list[str]:
    """Return the QEMU command of the VM, copying the template of the firmware variables once, with a monitor of the
    events with `events`, and the HTTP response `answer` served at ANSWER_URL by QEMU itself, for as long as the VM
    runs. With `answer`, the installer's log goes to INSTALL_LOG. With an `iso`, QEMU exits when the guest reboots or
    powers off, or pauses with `paused`, for boot_disk() to start the installed system.
    """
    accel, ovmf, arm = launch.accel, launch.ovmf, qemu_arch(launch.arch) == "aarch64"
    network = f"user,model={'virtio-net-pci' if arm else 'e1000'}"
    network += f",hostfwd=tcp:127.0.0.1:{ssh_port}-:22" if ssh_port else ""
    if answer:
        # commas doubled, which QEMU reads as part of the value
        network += ",guestfwd=tcp:10.0.2.100:80-cmd:cat " + shlex.quote(str(answer)).replace(",", ",,")
    if arm:
        # Xen runs at EL2, which the virtualization of the virt machine gives the guest; virtio-scsi, the machine
        # having no IDE, for the ISO, virtio-gpu, which dom0 drives, Xen giving it no framebuffer of EFI, its mode
        # following the window's size, and USB for the keyboard
        machine = [
            "-machine", "virt,virtualization=on,gic-version=3", "-device", "virtio-scsi-pci,id=scsi",
            "-device", "virtio-gpu-pci,xres=1024,yres=768",
            "-device", "qemu-xhci", "-device", "usb-kbd", "-device", "usb-tablet",
        ]  # fmt: skip
        panic = "pvpanic-pci"
    else:
        # OVMF exposes modes that fit in VRAM; limit it so the installer cannot select a huge framebuffer.
        machine = [
            "-machine", "q35", "-vga", "std", "-global", "VGA.xres=1024", "-global", "VGA.yres=768",
            "-global", "VGA.vgamem_mb=4",
        ]  # fmt: skip
        panic = "pvpanic"
        if disk_bus(launch) == "scsi":
            machine += ["-device", "virtio-scsi-pci,id=scsi"]
    # the installer's log, by a console dom0 drives itself, much faster than the serial console of Xen
    log = [
        "-device", "virtio-serial-pci", "-chardev", f"file,id=log,path={INSTALL_LOG}",
        "-device", "virtconsole,chardev=log",
    ] if answer else []  # fmt: skip
    cmd = [
        f"qemu-system-{qemu_arch(launch.arch)}", "-name", f"xcraft-{launch.name}", "-accel", accel, *machine,
        # emulated, aarch64's like the Neoverse N1 of the Ampere Altra: Xen traps the registers of the PMU of later
        # cores, like PMMIR_EL1, without emulating them, which panics dom0
        "-cpu", "host" if accel == "kvm" else "neoverse-n1" if launch.arch == "aarch64" else "max",
        "-smp", str(launch.cpus), "-m", str(launch.memory),
        # the flushes of the guest ignored: a crash of the host may lose the disk of the VM, which a test makes again
        "-drive", f"file={str(disk).replace(',', ',,')},format=qcow2,if=none,id=disk,cache=unsafe",
        "-device", f"{DISK_BUSES[disk_bus(launch)][0]},bootindex={1 if iso else 0}",
        *([
            "-drive", f"file={str(disk2).replace(',', ',,')},format=qcow2,if=none,id=disk2,cache=unsafe",
            "-device", DISK_BUSES[disk_bus(launch)][1],
        ] if disk2 else []),
        "-nic", network,
        *log,
        # QEMU's monitors take one connection at a time: the events have their own, see launch()
        *(["-qmp", _EVENTS] if events else []), "-qmp", "unix:qmp.sock,server=on,wait=off", "-monitor", "none",
        # a panic of a guest kernel with the driver of pvpanic stops it, rather than leaving it hung
        "-device", panic, "-action", "panic=shutdown",
        "-chardev", "stdio,id=serial,signal=off",
        "-serial", "chardev:serial", *(["-display", "none"] if headless else []),
    ]  # fmt: skip
    if ovmf:
        variables = directory / "OVMF_VARS.fd"
        if not variables.exists():
            shutil.copy2(ovmf[1], variables)
        cmd += [
            "-drive",
            f"if=pflash,format=raw,readonly=on,file={str(ovmf[0]).replace(',', ',,')}",
            "-drive",
            "if=pflash,format=raw,file=OVMF_VARS.fd",
        ]
    if iso:
        # first in the boot order, which UEFI follows too, rather than the boot entry an installation adds to the
        # firmware variables, where -boot order=d is only for the BIOS
        cd = ["-device", "scsi-cd,drive=cdrom,bus=scsi.0"] if arm else [
            "-device", "ide-cd,drive=cdrom,bus=ide.2",
        ]  # fmt: skip
        cd[-1] += f",id={_CD},bootindex=0"
        cmd += [
            "-drive",
            f"file={str(iso.absolute()).replace(',', ',,')},format=raw,media=cdrom,readonly=on,if=none,id=cdrom",
            *cd, *(["-action", "reboot=shutdown,shutdown=pause"] if paused else ["-no-reboot"]),
        ]  # fmt: skip
    cmd += ["-boot", "menu=on"]
    return [*cmd, *launch.qemu_args]


def port_free(port: int) -> bool:
    """Return whether `port` is free on localhost, for QEMU to forward."""
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # free too just after its VM stopped, in TIME_WAIT
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def free_port(start: int = 2222) -> int:
    """Return the first port from `start` free on localhost."""
    if port := next((p for p in range(start, start + 100) if port_free(p)), None):
        return port
    msg = f"no free port from {start} to {start + 99} on localhost: give one with --ssh-port"
    raise RuntimeError(msg)


def wait(
    proc: subprocess.Popen[bytes], directory: Path, events: Monitor | None = None, *, paused: bool = False
) -> str | None:
    """Wait for a foreground VM, stopping it on Ctrl-C, and return why it stopped, from the `events` of QEMU, if given,
    or guest-panic when its serial console shows one. A VM `paused` when the guest stops, see qemu_command(), stays
    paused when it reboots, for boot_disk(), and QEMU exits otherwise.
    """
    reason = None
    panicked, done = threading.Event(), threading.Event()
    watcher = threading.Thread(target=_stop_on_panic, args=(directory, panicked, done), daemon=True)
    watcher.start()
    try:
        if events:
            reason = _stop_reason(events, first=paused)
        if paused and reason == "guest-reset" and not panicked.is_set():
            return reason
        if paused:
            stop(directory)
        if code := proc.wait():
            raise subprocess.CalledProcessError(code, proc.args)
    except KeyboardInterrupt:
        stop(directory)
        proc.wait(timeout=10)
        raise
    finally:
        done.set()
        watcher.join()
    return "guest-panic" if panicked.is_set() else reason


PANIC = re.compile(rb"Kernel panic - not syncing|Panic on CPU \d+")
"""A panic of Linux or Xen on the serial console."""


def _stop_on_panic(directory: Path, panicked: threading.Event, done: threading.Event) -> None:
    """Stop the VM once its serial console shows a panic, setting `panicked`, until `done`: pvpanic does not tell QEMU
    those of dom0, which hangs on aarch64, or of Xen, which reboots.
    """
    seen = 0
    while not done.wait(1):
        with contextlib.suppress(OSError), (directory / "serial.log").open("rb") as log:
            log.seek(max(seen - 64, 0))  # a message cut in two by the reads
            data = log.read()
            if PANIC.search(data):
                panicked.set()
                if done.wait(2):  # the rest of its message: not once its VM stopped, another may run there
                    return
                with contextlib.suppress(OSError, RuntimeError), Monitor(directory) as monitor:
                    monitor.execute("quit")
                return
            seen = log.tell()


def _stop_reason(events: Monitor, *, first: bool = False) -> str | None:
    """Return the reason of the SHUTDOWN event of the guest, like guest-reset, which -no-reboot turns into a stop,
    guest-shutdown, guest-panic or host-qmp-quit, or None: the last one, once QEMU exits, or the `first` one.
    """
    events.client.settimeout(None)  # as long as the guest runs
    reason = None
    while line := events.stream.readline():
        if (event := _Event.model_validate_json(line)).event == "SHUTDOWN":
            reason = event.data.reason
            if first:
                break
    return reason


def stop(directory: Path) -> None:
    """Stop the QEMU of `directory` at once, if it runs, and wait for it to exit."""
    with contextlib.suppress(ConnectionError, FileNotFoundError, RuntimeError), Monitor(directory) as monitor:
        monitor.execute("quit")
    for _ in range(100):
        if not running(directory):
            return
        time.sleep(0.1)
    msg = f"QEMU did not stop: see {directory / 'qemu.log'}"
    raise RuntimeError(msg)


def boot_disk(directory: Path) -> None:
    """Boot the installed disk in the VM of `directory`, paused once its installer asked to reboot: without the ISO, nor
    the answer file, rebooting and powering off like an installed host then, like after xcraft vm start.
    """
    withdraw_answer(directory)
    with Monitor(directory) as monitor:
        monitor.execute("eject", {"id": _CD, "force": True})
        monitor.execute("set-action", {"reboot": "reset", "shutdown": "poweroff"})
        monitor.execute("system_reset")
        monitor.execute("cont")
    session = Session.model_validate_json((directory / "session.json").read_text())
    write_atomically(
        directory / "session.json", session.model_copy(update={"iso": None}).model_dump_json(indent=2) + "\n"
    )


INSTALLED = "The installation completed successfully"
FAILED = "INSTALL FAILED"


def installation_failure(log: str) -> str | None:
    """Return why the unattended installation of `log` failed, as it says, or None when it succeeded."""
    log = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]|\r", "", log)
    if FAILED in log:
        lines = log[log.rfind("\n", 0, log.index(FAILED)) + 1 :].splitlines()  # from the start of its line
        # the traceback, until the exception
        end = next((i for i, line in enumerate(lines) if re.match(r"(\w+\.)*\w*(Error|Exception)\b", line)), 12)
        return "the installation failed:\n" + "\n".join(lines[: end + 1])
    if INSTALLED not in log:
        return "the installer told neither its success nor its failure"
    return None


def press(monitor: Monitor, keys: list[str]) -> None:
    """Press a QEMU key-code chord, releasing it before the next command."""
    monitor.execute("send-key", {"keys": [{"type": "qcode", "data": key} for key in keys], "hold-time": 1})
    time.sleep(0.02)


def send(directory: Path, data: bytes) -> None:
    """Write serial input without blocking forever on a stopped or unresponsive guest."""
    fd = os.open(directory / "serial.in", os.O_WRONLY | os.O_NONBLOCK)
    deadline = time.monotonic() + 10
    try:
        while data:
            if not select.select([], [fd], [], max(0, deadline - time.monotonic()))[1]:
                msg = "timed out sending serial input"
                raise TimeoutError(msg)
            try:
                data = data[os.write(fd, data) :]
            except BlockingIOError:
                continue
    finally:
        os.close(fd)


def type_text(monitor: Monitor, text: str) -> None:
    """Type text using the US keyboard layout, for shells on graphical virtual terminals."""
    keys = "spc grave minus equal bracket_left bracket_right backslash semicolon apostrophe comma dot slash ret tab"
    punctuation = dict(zip(" `-=[]\\;',./\n\t", keys.split(), strict=True))
    shifted = dict(zip('~_+{}|:"<>?!@#$%^&*()', "`-=[]\\;',./1234567890", strict=True))
    chords: list[list[str]] = []
    for character in text:
        base = shifted.get(character, character.lower())
        if base not in punctuation and not (base.isascii() and base.isalnum()):
            msg = f"cannot type {character!r} with the US keyboard mapping"
            raise ValueError(msg)
        chords.append(
            [*(["shift"] if character in shifted or character.isupper() else []), punctuation.get(base, base)]
        )
    for chord in chords:
        press(monitor, chord)


def kernel_line(screen: Sequence[str]) -> int:
    """Return how many lines below the first one of the entry in GRUB's editor the kernel's is."""
    first = next((i for i, line in enumerate(screen) if "setparams" in line), None)
    kernel = next((i for i, line in enumerate(screen) if "/vmlinuz" in line), None)
    if first is None or kernel is None:
        msg = "no kernel in the default boot entry, in GRUB's editor"
        raise RuntimeError(msg)
    return kernel - first


def _render(data: bytes, columns: int = 200, lines: int = 60) -> list[str]:
    """Return the screen of serial output, by default wide enough for GRUB's on the firmware's console."""
    import pyte  # noqa: PLC0415, imported once needed, not at each start, like the completions'

    screen = pyte.Screen(columns, lines)
    pyte.ByteStream(screen).feed(data)
    return screen.display


def _wait_serial(directory: Path, found: Callable[[bytes], bool], what: str, timeout: float, start: int = 0) -> bytes:
    """Return the serial output from `start` once `found` in it, before `timeout`."""
    deadline = time.monotonic() + timeout
    while not found(data := (directory / "serial.log").read_bytes()[start:]):
        if time.monotonic() > deadline:
            msg = f"timed out waiting for {what} on the serial console"
            raise TimeoutError(msg)
        if not running(directory):
            msg = "QEMU stopped"
            raise RuntimeError(msg)
        time.sleep(0.1)
    return data


def edit_default_entry(directory: Path, args: str, timeout: float = 120) -> None:
    """Add `args` to the kernel command line of the default entry of the GRUB menu, and wait for the kernel booted with
    them.
    """
    _wait_serial(directory, lambda data: b"Press enter to boot" in data, "GRUB's menu", timeout)
    start = (directory / "serial.log").stat().st_size
    # QEMU's monitor takes one connection at a time, like the one of running(), which waiting checks
    with Monitor(directory) as monitor:
        press(monitor, ["e"])
    editor = _wait_serial(
        directory, lambda data: "/vmlinuz" in "".join(_render(data)), "the kernel in GRUB's editor", timeout, start
    )
    with Monitor(directory) as monitor:
        for _ in range(kernel_line(_render(editor))):
            press(monitor, ["down"])
        press(monitor, ["ctrl", "e"])
        type_text(monitor, f" {args}")
        press(monitor, ["ctrl", "x"])
    booted = re.compile(rb"Kernel command line: [^\r\n]*" + re.escape(args.encode()))
    _wait_serial(directory, lambda data: bool(booted.search(data)), "the kernel booted with them", timeout, start)


def boot_with(proc: subprocess.Popen[bytes], directory: Path, args: str) -> None:
    """Boot the default entry of the GRUB menu with `args`, or stop the VM when that fails, not to leave it running in a
    state nobody asked for.
    """
    try:
        edit_default_entry(directory, args)
    except BaseException:
        proc.terminate()
        proc.wait(timeout=10)
        raise


def collect(directory: Path, destination: Path) -> None:
    """Copy the session and logs of the VM to `destination`, with its serial console as text, and its status."""
    destination.mkdir(parents=True, exist_ok=False)
    for name in ("session.json", "serial.log", "qemu.log", INSTALL_LOG):
        if (directory / name).is_file():
            shutil.copy2(directory / name, destination / name)
    if (destination / "serial.log").exists():
        screen = _render((destination / "serial.log").read_bytes(), 80, 24)
        (destination / "console.txt").write_text("\n".join(screen) + "\n")
    if running(directory):
        with Monitor(directory) as monitor:
            (destination / "status.json").write_text(json.dumps(monitor.execute("query-status"), indent=2) + "\n")
            monitor.execute("screendump", {"filename": str((destination / "screen.png").absolute()), "format": "png"})
