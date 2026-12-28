"""Real QEMU media attachment, persistent sessions, and guest console transports."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from tests import xcraft
from xcraft import display, process
from xcraft.commands import vm as commands_vm
from xcraft.commands.vm import show
from xcraft.distribution import upload
from xcraft.machines import vm


class Image(BaseModel):
    """The disk image details reported by QEMU."""

    filename: str
    format: str
    size: int = Field(alias="virtual-size")


class Inserted(BaseModel):
    """A disk or CD-ROM inserted into a QEMU block device."""

    image: Image


class Block(BaseModel):
    """A QEMU block device, which can have no media."""

    inserted: Inserted | None = None


def boot_vm(socket_path: Path, *args: str) -> list[Image]:
    """Boot with the real CLI and QEMU, inspect the attached media through QMP, and quit, which fails the boot: the
    installer did not ask to reboot.
    """
    return attached(socket_path, [
        "vm", "boot-iso", "--accel", "tcg", "--headless", "--memory", "512", "--cpus", "1", "--ssh-port", "0",
        "--arch", "x86_64_v2", "--qemu-arg=-S", "--qemu-arg=-qmp", f"--qemu-arg=unix:{socket_path},server=on,wait=off",
        *args,
    ], failure="QEMU was told to quit, like by xcraft vm stop --force. The installer did not request a reboot",
    )  # fmt: skip


def attached(socket_path: Path, args: list[str], failure: str | None = None) -> list[Image]:
    """Run the real CLI with `args`, which launch QEMU with its QMP at `socket_path`, inspect the attached media through
    it, and quit, which succeeds, or fails with the message `failure`.
    """
    socket_path.unlink(missing_ok=True)
    cmd = [sys.executable, "-m", "xcraft", *args]
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True
    ) as vm:
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(10)
                for _ in range(200):
                    try:
                        client.connect(str(socket_path))
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        if vm.poll() is not None:
                            pytest.fail(vm.communicate()[0])
                        time.sleep(0.05)
                else:
                    pytest.fail("QEMU did not open its monitor")
                with client.makefile("rw") as monitor:
                    assert "QMP" in json.loads(monitor.readline())

                    def execute(command: str) -> object:
                        monitor.write(json.dumps({"execute": command}) + "\n")
                        monitor.flush()
                        while line := monitor.readline():
                            response = TypeAdapter(dict[str, JsonValue]).validate_json(line)
                            assert "error" not in response, response
                            if "return" in response:
                                return response["return"]
                        pytest.fail("QEMU closed its monitor")

                    execute("qmp_capabilities")
                    blocks = TypeAdapter(list[Block]).validate_python(execute("query-block"))
                    execute("quit")
            output = vm.communicate(timeout=10)[0]
            assert vm.returncode == (1 if failure else 0), output
            assert failure is None or failure in " ".join(output.split()), output
            return [block.inserted.image for block in blocks if block.inserted]
        finally:
            if vm.poll() is None:
                os.killpg(vm.pid, signal.SIGTERM)
                vm.communicate(timeout=10)


@pytest.mark.skipif(not (shutil.which("qemu-system-x86_64") and shutil.which("qemu-img")), reason="needs QEMU")
def should_start_again_from_the_disk_it_created(unprepared_root: Path, tmp_path: Path) -> None:
    try:
        code, _ = vm.firmware(None, None)
    except RuntimeError as exc:
        pytest.skip(str(exc))
    # Blank CD media is enough to inspect attachment: -S keeps the CPUs paused throughout the test. Published in a stage
    # of a storage, which serves it like the website of a bucket.
    isos = tmp_path / "storage/isos/9.0/testing/latest"
    isos.mkdir(parents=True)
    (isos / "toy-1.0-a1-x86_64_v2.iso").write_bytes(bytes(2048))
    (isos / "toy-1.0-a1-x86_64_v2-netinstall.iso").write_bytes(bytes(2048))
    sha256 = hashlib.sha256(bytes(2048)).hexdigest()
    (isos / upload.SUMS).write_text(
        f"{'0' * 64}  toy-1.0-a1-x86_64_v2-netinstall.iso\n{sha256}  toy-1.0-a1-x86_64_v2.iso\n"
    )
    server = vm.served_directory(tmp_path / "storage")
    url = f"http://127.0.0.1:{server.server_address[1]}"
    with (unprepared_root / "xcraft.toml").open("a") as config:
        config.write(f'[publish]\nrelease = "9.0"\n[remote.local]\nurl = "{url}"\n')
    disk = unprepared_root / ".xcraft/vm/x86_64_v2/disk.qcow2"
    disk2 = disk.with_name("disk2.qcow2")
    try:
        # a corrupted one is not booted
        status, output = xcraft(
            "vm", "boot-iso", "--stage", "testing", "--from", "local", "--netinstall", "--qemu-arg=-version"
        )  # which QEMU would only show
        assert status == 1, output
        assert "toy-1.0-a1-x86_64_v2-netinstall.iso can't be booted" in output
        assert "SHA-256 checksum differs from the value in SHA256SUMS" in output
        images = boot_vm(tmp_path / "qmp", "--stage", "testing", "--from", "local", "--disk-size", "16M")
    finally:
        server.shutdown()
    # downloaded for the session of xcraft vm boot-iso only
    iso = next(Path(image.filename) for image in images if image.filename.endswith(".iso"))
    assert iso.name == "toy-1.0-a1-x86_64_v2.iso"
    assert iso.parent.parent == unprepared_root / ".xcraft/tmp"
    assert not iso.exists()
    # with a second disk, blank, of the same size
    assert {image.filename for image in images} == {str(disk), str(disk2), str(iso), str(code), "OVMF_VARS.fd"}
    assert {image.size for image in images if image.format == "qcow2"} == {16 * 2**20}
    inode = disk.stat().st_ino
    variables = disk.parent / "OVMF_VARS.fd"
    vars_inode = variables.stat().st_ino
    # started again from its disk, with the options of the boot, its QMP socket and paused CPUs too
    images = attached(tmp_path / "qmp", ["vm", "start", "--headless", "--foreground"])
    assert [image for image in images if image.format == "qcow2"] == [
        Image(filename=str(path), format="qcow2", **{"virtual-size": 16 * 2**20}) for path in (disk, disk2)
    ]
    assert str(iso) not in {image.filename for image in images}
    assert disk.stat().st_ino == inode
    assert variables.stat().st_ino == vars_inode
    # No containers or build preparation are needed when using existing media or starting the installed disk.
    assert not (unprepared_root / "xcraft.lock").exists()
    assert not (unprepared_root / ".xcraft/cache").exists()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--arch", "aarch64", "--bios"], "--bios requires x86. Use UEFI for aarch64."),
        (["--arch", "aarch64", "--disk-bus", "sata"], "--disk-bus sata requires x86. The aarch64"),
        (["--disk-bus", "ide"], "'ide' is not one of 'sata',"),
        (["--memory", "0"], "'--memory': Input should be greater than or equal to 512"),
        (["--cpus", "0"], "'--cpus': Input should be greater than or equal to 1"),
        (["--start", "--background"], "--start waits for the installer to request a reboot"),
    ],
)
def should_reject_invalid_options_before_making_anything(unprepared_root: Path, args: list[str], message: str) -> None:
    code, output = xcraft("vm", "boot-iso", *args)
    assert code == 2, output
    assert message in " ".join(output.split())
    assert not (unprepared_root / ".xcraft").exists()


def should_boot_the_iso_by_the_former_name_of_the_command_too(unprepared_root: Path) -> None:
    code, output = xcraft("boot", "--iso", "x.iso", "--stage", "s")
    assert code == 2, output
    assert "xcraft boot is deprecated and will be removed. Use xcraft vm boot-iso" in output
    assert "Choose either --iso or --stage" in " ".join(output.split())


def should_take_the_short_names_of_the_vm_commands(unprepared_root: Path) -> None:
    assert xcraft("vm", "st") == xcraft("vm", "status")
    code, output = xcraft("vm", "boot", "--iso", "x.iso", "--stage", "s")
    assert code == 2, output
    assert "warning" not in output
    assert "Choose either --iso or --stage" in " ".join(output.split())


def should_refuse_a_vm_directory_of_other_content(unprepared_root: Path, tmp_path: Path) -> None:
    (tmp_path / "mine").write_text("kept")
    code, output = xcraft("vm", "boot-iso", "--vm-dir", str(tmp_path))
    assert code == 2, output
    assert "has no saved VM session. Choose an empty" in " ".join(output.replace("│", "").split())
    assert (tmp_path / "mine").read_text() == "kept"
    # nor the state of the project, with its caches
    (unprepared_root / ".xcraft/cache").mkdir(parents=True)
    code, output = xcraft("vm", "boot-iso", "--vm-dir", str(unprepared_root / ".xcraft"))
    assert code == 2, output
    assert "has no saved VM session. Choose an empty" in " ".join(output.replace("│", "").split())


@pytest.mark.usefixtures("unprepared_root")
def should_refuse_vm_commands_without_a_session() -> None:
    for command in ("start", "ssh", "ssh-copy-id"):
        code, output = xcraft("vm", "--arch", "x86_64_v2", command)
        assert code == 1, output
        assert "No saved VM session" in output


def old_session(root: Path) -> None:
    """Write the session of a VM launched by an xcraft without xcraft vm start: without its options."""
    session = root / ".xcraft/vm/x86_64_v2"
    session.mkdir(parents=True)
    (session / "session.json").write_text(
        json.dumps({"pid": 0, "arch": "x86_64_v2", "disk": "disk.qcow2", "iso": None, "ssh_port": 0, "command": []})
    )


def should_refuse_to_start_vms_of_older_xcraft_versions(unprepared_root: Path) -> None:
    old_session(unprepared_root)
    code, output = xcraft("vm", "--arch", "x86_64_v2", "start")
    assert code == 1, output
    assert "created by an older xcraft" in " ".join(output.split())


def should_refuse_ssh_to_a_vm_not_running(unprepared_root: Path) -> None:
    old_session(unprepared_root)
    for command in ("ssh", "ssh-copy-id"):
        code, output = xcraft("vm", "--arch", "x86_64_v2", command)
        assert code == 1, output
        assert "no VM running in" in " ".join(output.split())


def should_log_in_by_keys_only_without_a_terminal(unprepared_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ssh cannot ask for the password then: it would fail to ask until sshd closes the connection
    old_session(unprepared_root)
    monkeypatch.setenv("XCRAFT_ARCH", "x86_64_v2")  # the default session, whatever the host's architecture
    commands = []
    message = "root@127.0.0.1: Permission denied (publickey,password).\n"

    def refused(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        Path(command[command.index("-E") + 1]).write_text(message)  # ssh's own messages
        return subprocess.CompletedProcess(command, 255)

    monkeypatch.setattr(vm, "ssh_port", lambda _: 2222)
    monkeypatch.setattr(process, "run", refused)
    for terminal, batch in ((True, False), (False, True)):
        monkeypatch.setattr(commands_vm, "_terminal", lambda terminal=terminal: terminal)
        code, output = xcraft("vm", "--arch", "x86_64_v2", "ssh", "true")
        assert code == 255, output
        assert ("BatchMode=yes" in commands[-1]) == batch
        assert "Permission denied" in output
        assert ("sshpass -e xcraft vm ssh-copy-id --ask-password" in output) == batch
        assert ("$SSHPASS" in output) == batch
    directory = unprepared_root / "another vm"
    shutil.copytree(unprepared_root / ".xcraft/vm/x86_64_v2", directory)
    monkeypatch.setenv("SSHPASS", "test-password")
    code, output = xcraft("vm", "--vm-dir", str(directory), "ssh-copy-id", "-i", "test key.pub", "--ask-password")
    assert code == 1, output
    assert "$SSHPASS" in output
    assert f"sshpass -e xcraft vm --vm-dir '{directory}' ssh-copy-id --ask-password --identity 'test key.pub'" in output
    assert "test-password" not in output
    # like a reboot closing the connection, which ssh does not write with -E: logged in, no password to give
    message = ""
    code, output = xcraft("vm", "--arch", "x86_64_v2", "ssh", "reboot")
    assert code == 255, output
    assert "sshpass" not in output


class Boot(BaseModel):
    """A boot of the guest that xcraft vm wait reaches, as systemd tells it."""

    id: str
    state: str
    failed: list[str] = []


def should_wait_for_the_end_of_a_new_boot(
    unprepared_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The script of xcraft vm wait runs for real, but for the commands telling the boots, None when ssh can't reach it.
    old_session(unprepared_root)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, script in {
        "cat": 'echo "$BOOT"',
        "timeout": 'shift; exec "$@"',
        "systemctl": 'if [ "$1" = is-system-running ]; then echo "$STATE"; else printf "%s failed\\n" $FAILED; fi',
        "systemd-analyze": 'echo "Startup finished in 1.5s (kernel) + 30s (userspace) = 31.5s"',
    }.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{script}\n")
        (bin_dir / name).chmod(0o755)
    boots: list[Boot | None] = []

    def guest(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if (boot := boots.pop(0)) is None:
            return subprocess.CompletedProcess(command, commands_vm.SSH_FAILED, "", "Connection refused")
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "BOOT": boot.id, "STATE": boot.state}
        return subprocess.run(
            ["sh", "-c", command[-1]],
            check=False,
            capture_output=True,
            text=True,
            env={**env, "FAILED": " ".join(boot.failed)},
        )

    monkeypatch.setattr(vm, "ssh_port", lambda _: 2222)
    monkeypatch.setattr(process, "run", guest)
    monkeypatch.setattr(commands_vm, "WAIT_INTERVAL", 0)
    boots += [None, Boot(id="first", state="running")]
    code, output = xcraft("vm", "--arch", "x86_64_v2", "wait")
    assert (code, output.split()[:4]) == (0, ["boot", "first", "state", "running"]), output
    assert "Startup finished in 1.5s" in output
    # ssh still reaches the boot going down, then none, until the next one finishes
    boots += [Boot(id="first", state="stopping"), None, Boot(id="second", state="degraded", failed=["xapi.service"])]
    code, output = xcraft("vm", "--arch", "x86_64_v2", "wait", "--reboot")
    assert (code, output.split()[:4]) == (1, ["boot", "second", "state", "degraded"]), output
    assert "failed: xapi.service" in output
    assert not boots
    # a panic fails the wait at once, and only it: the next one looks at the serial console after it
    session = unprepared_root / ".xcraft/vm/x86_64_v2"
    (session / "serial.log").write_bytes(b"(XEN) ****************************************\r\n(XEN) Panic on CPU 0:\r\n")
    boots += [Boot(id="second", state="running")]
    code, output = xcraft("vm", "--arch", "x86_64_v2", "wait")
    assert code == 1, output
    assert "The serial console reported a VM panic" in output
    assert list(session.glob("panic-*/serial.log"))
    code, output = xcraft("vm", "--arch", "x86_64_v2", "wait")
    assert (code, output.split()[:4]) == (0, ["boot", "second", "state", "running"]), output
    # --reboot fails when the boot to skip keeps running, rather than wait for a reboot not coming, but not while it
    # goes down
    monkeypatch.setattr(commands_vm, "REBOOT_GRACE", 0)
    boots += [Boot(id="second", state="running")]
    code, output = xcraft("vm", "--arch", "x86_64_v2", "wait", "--reboot")
    assert code == 1, output
    assert "The VM is still on boot second. State: running" in " ".join(output.split())
    boots += [Boot(id="second", state="stopping"), Boot(id="third", state="running")]
    code, output = xcraft("vm", "--arch", "x86_64_v2", "wait", "--reboot")
    assert (code, output.split()[:4]) == (0, ["boot", "third", "state", "running"]), output
    monkeypatch.setattr(commands_vm, "WAIT_INTERVAL", 0.2)
    boots += [None] * 100
    code, output = xcraft("vm", "--arch", "x86_64_v2", "wait", "--timeout", "1")
    assert code == 1, output
    assert "The VM did not finish booting within 1s" in output
    assert list((unprepared_root / ".xcraft/vm/x86_64_v2").glob("timeout-*/session.json"))


@pytest.mark.usefixtures("unprepared_root")
def should_refuse_grub_menu_edits_when_booting_with_bios() -> None:
    code, output = xcraft("vm", "boot-iso", "--kernel-args", "quiet", "--bios")
    assert code == 2, output
    assert "--kernel-args and --unattended need UEFI" in " ".join(output.split())


def should_refuse_unattended_boot_without_answer_file(unprepared_root: Path, tmp_path: Path) -> None:
    iso = tmp_path / "installer.iso"
    iso.touch()
    code, output = xcraft("vm", "boot-iso", "--unattended", "--iso", str(iso))
    assert code == 2, output
    assert "No unattended answer file" in output
    assert not (unprepared_root / ".xcraft").exists()


def should_refuse_answers_without_unattended_boot(unprepared_root: Path, tmp_path: Path) -> None:
    iso = tmp_path / "installer.iso"
    iso.touch()
    code, output = xcraft("vm", "boot-iso", "--answer", "keymap=fr", "--iso", str(iso))
    assert code == 2, output
    assert "--answer needs --unattended" in " ".join(output.split())
    assert not (unprepared_root / ".xcraft").exists()


def should_refuse_a_fast_boot_without_unattended_boot(unprepared_root: Path, tmp_path: Path) -> None:
    iso = tmp_path / "installer.iso"
    iso.touch()
    code, output = xcraft("vm", "boot-iso", "--fast", "--iso", str(iso))
    assert code == 2, output
    assert "--fast needs --unattended" in " ".join(output.split())
    assert not (unprepared_root / ".xcraft").exists()


def should_set_the_answers_in_the_answer_file() -> None:
    text = (
        '<?xml version="1.0"?>\n<!-- the <installation> of test VMs -->\n<installation srtype="ext">\n'
        "  <primary-disk>sda</primary-disk>\n  <keymap>us</keymap>\n</installation>\n"
    )
    edited = vm.answered(
        text, ["keymap=fr", "primary-disk.fs-type=ext4", "system-snapshot.name=installed", ".mode=upgrade"]
    )
    # the text and the attributes of the elements, those missing added, the comments kept
    assert edited.startswith(text[: text.index("<installation srtype")])
    assert '<primary-disk fs-type="ext4">sda</primary-disk>' in edited
    assert "<keymap>fr</keymap>" in edited
    assert '<system-snapshot name="installed" />' in edited
    assert '<installation srtype="ext" mode="upgrade">' in edited
    assert vm.answered(text, []).count("<keymap>us</keymap>") == 1
    with pytest.raises(ValueError, match=r"Use NAME=VALUE, NAME\.ATTR=VALUE or \.ATTR=VALUE") as error:
        vm.answered(text, ["root-password:secret"])
    assert "secret" not in str(error.value)
    with pytest.raises(ValueError, match=r"Invalid --answer field 'bad\.field\.name'") as error:
        vm.answered(text, ["keymap=fr", "bad.field.name=secret"])
    assert "secret" not in str(error.value)
    with pytest.raises(ValueError, match="Invalid --answer field ''"):
        vm.answered(text, ["=x"])


def should_serve_the_answer_file_to_the_guest(tmp_path: Path) -> None:
    response = vm.answer_response(tmp_path, "<installation/>\n")
    assert response.read_bytes() == (
        b"HTTP/1.0 200 OK\r\nContent-Type: application/xml\r\nContent-Length: 16\r\n\r\n<installation/>\n"
    )
    launch = vm.Launch(name="test", memory=512, cpus=1, accel="tcg", ovmf=None, qemu_args=[])
    cmd = vm.qemu_command(
        tmp_path, launch, disk=tmp_path / "disk", iso=None, ssh_port=0, headless=True, answer=response
    )
    assert f"guestfwd=tcp:10.0.2.100:80-cmd:cat {response}" in cmd[cmd.index("-nic") + 1]
    # the installer's log on a virtio console, written to install.log of the session
    assert "file,id=log,path=install.log" in cmd
    assert "virtconsole,chardev=log" in cmd
    cmd = vm.qemu_command(tmp_path, launch, disk=tmp_path / "disk", iso=None, ssh_port=0, headless=True)
    assert "virtio-serial-pci" not in cmd


def should_read_the_root_password_of_the_answer_file(tmp_path: Path) -> None:
    assert vm.root_password(tmp_path) is None  # not installed unattended
    for text, password in {
        "<installation><root-password>xcp-ng</root-password></installation>": "xcp-ng",
        '<installation><root-password type="plaintext">secret</root-password></installation>': "secret",
        '<installation><root-password type="hash">$6$salt$hash</root-password></installation>': None,
        "<installation><root-password/></installation>": None,
        "<installation/>": None,
    }.items():
        vm.answer_response(tmp_path, text)
        assert vm.root_password(tmp_path) == password, text


def should_stop_serving_the_answer_file_to_the_installed_system(tmp_path: Path) -> None:
    vm.withdraw_answer(tmp_path)  # not installed unattended: nothing to withdraw
    assert not (tmp_path / "unattended.http").exists()
    response = vm.answer_response(tmp_path, "<installation><root-password>secret</root-password></installation>")
    vm.withdraw_answer(tmp_path)
    assert response.read_bytes() == b"HTTP/1.0 404 Not Found\r\nContent-Length: 0\r\n\r\n"
    # still known to xcraft vm ssh, for ssh-copy-id
    assert vm.root_password(tmp_path) == "secret"
    # in a session of an older xcraft, only in the response
    vm.answer_response(tmp_path, "<installation><root-password>secret</root-password></installation>")
    (tmp_path / "unattended.xml").unlink()
    assert vm.root_password(tmp_path) == "secret"


# GRUB's editor, as it shows the default entry of host-installer's grub.cfg
EDITOR = """
                                                       GRUB version 2.12
 ┌──────────────────────────────────────────────────────────────────────────────────────────────┐
 │                                                                                              │
 │setparams 'install'                                                                           │
 │                                                                                              │
 │    multiboot2 /boot/xen.gz dom0_max_vcpus=1-16 dom0_mem=max:8192M com1=115200,8n1 console=com1│
 │    module2 /boot/vmlinuz console=hvc0 console=tty0                                           │
 │    module2 /install.img                                                                      │
 └──────────────────────────────────────────────────────────────────────────────────────────────┘
""".splitlines()


def should_find_the_kernel_line_in_the_grub_editor() -> None:
    assert vm.kernel_line(EDITOR) == 3
    with pytest.raises(RuntimeError, match="No kernel"):
        vm.kernel_line([line.replace("vmlinuz", "linux") for line in EDITOR])


def should_fail_when_qemu_is_not_installed(
    unprepared_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iso = tmp_path / "installer.iso"
    iso.touch()
    monkeypatch.setenv("PATH", "")
    code, output = xcraft("vm", "boot-iso", "--iso", str(iso), "--accel", "tcg", "--arch", "x86_64_v2")
    assert code == 1, output
    assert "Missing qemu-system-x86_64" in output
    assert not (unprepared_root / ".xcraft").exists()
    code, output = xcraft("vm", "boot-iso", "--iso", str(iso), "--arch", "aarch64")
    assert code == 1, output
    assert "Missing qemu-system-aarch64" in output


def should_boot_aarch64_vms_on_the_virt_machine_with_uefi(tmp_path: Path) -> None:
    firmware = (tmp_path / "code.fd", tmp_path / "vars.fd")
    for path in firmware:
        path.touch()
    launch = vm.Launch(name="test", memory=512, cpus=1, accel="tcg", ovmf=firmware, qemu_args=[], arch="aarch64")
    cmd = vm.qemu_command(tmp_path, launch, disk=tmp_path / "disk", iso=tmp_path / "iso", ssh_port=2222, headless=True)
    # EL2 for Xen, the core of the Ampere Altra, virtio, the machine having no IDE, the disk sda, the ISO first
    assert cmd[:2] == ["qemu-system-aarch64", "-name"]
    assert cmd[cmd.index("-machine") + 1] == "virt,virtualization=on,gic-version=3"
    assert cmd[cmd.index("-cpu") + 1] == "neoverse-n1"
    assert "scsi-hd,drive=disk,bus=scsi.0,bootindex=1" in cmd
    assert "scsi-cd,drive=cdrom,bus=scsi.0,id=cd,bootindex=0" in cmd
    assert cmd[cmd.index("-drive") + 1].endswith(",cache=unsafe")  # the flushes of the guest ignored
    assert cmd[cmd.index("-nic") + 1].startswith("user,model=virtio-net-pci,hostfwd=")
    assert "pvpanic-pci" in cmd
    assert "-vga" not in cmd
    assert (tmp_path / "OVMF_VARS.fd").exists()
    # an x86 VM as before, like those of the sessions of earlier versions, without their architecture
    old = vm.Launch.model_validate({k: v for k, v in launch.model_dump().items() if k != "arch"})
    cmd = vm.qemu_command(tmp_path, old, disk=tmp_path / "disk", iso=None, ssh_port=0, headless=True)
    assert cmd[0] == "qemu-system-x86_64"
    assert cmd[cmd.index("-machine") + 1] == "q35"
    assert cmd[cmd.index("-cpu") + 1] == "max"
    assert "ide-hd,drive=disk,bus=ide.0,bootindex=0" in cmd


def should_put_the_disk_on_the_controller_chosen(tmp_path: Path) -> None:
    launch = vm.Launch(name="test", memory=512, cpus=1, accel="tcg", ovmf=None, qemu_args=[], disk_bus="nvme")
    cmd = vm.qemu_command(
        tmp_path, launch, disk=tmp_path / "disk", disk2=tmp_path / "disk2", iso=tmp_path / "iso", ssh_port=0,
        headless=True,
    )  # fmt: skip
    # the ISO on the SATA of q35 still, and the second disk on a controller of its own
    assert "nvme,drive=disk,serial=xcraft,bootindex=1" in cmd
    assert "nvme,drive=disk2,serial=xcraft2" in cmd
    assert "ide-cd,drive=cdrom,bus=ide.2,id=cd,bootindex=0" in cmd
    assert "virtio-scsi-pci,id=scsi" not in cmd
    cmd = vm.qemu_command(
        tmp_path, launch.model_copy(update={"disk_bus": "scsi"}), disk=tmp_path / "disk", disk2=tmp_path / "disk2",
        iso=None, ssh_port=0, headless=True,
    )  # fmt: skip
    assert "virtio-scsi-pci,id=scsi" in cmd
    assert "scsi-hd,drive=disk,bus=scsi.0,bootindex=0" in cmd
    assert "scsi-hd,drive=disk2,bus=scsi.0" in cmd
    # on SATA, the second disk takes the port before the one of the ISO
    cmd = vm.qemu_command(
        tmp_path, launch.model_copy(update={"disk_bus": None}), disk=tmp_path / "disk", disk2=tmp_path / "disk2",
        iso=tmp_path / "iso", ssh_port=0, headless=True,
    )  # fmt: skip
    assert "ide-hd,drive=disk,bus=ide.0,bootindex=1" in cmd
    assert "ide-hd,drive=disk2,bus=ide.1" in cmd
    # the ISO on the virtio-scsi of aarch64 still
    arm = launch.model_copy(update={"arch": "aarch64", "ovmf": (tmp_path / "code.fd", tmp_path / "vars.fd")})
    for path in arm.ovmf or ():
        path.touch()
    cmd = vm.qemu_command(tmp_path, arm, disk=tmp_path / "disk", iso=tmp_path / "iso", ssh_port=0, headless=True)
    assert "nvme,drive=disk,serial=xcraft,bootindex=1" in cmd
    assert "scsi-cd,drive=cdrom,bus=scsi.0,id=cd,bootindex=0" in cmd


def should_find_the_uefi_firmware_of_the_architecture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for arch, directory, names in (
        ("x86_64", "x64", ("OVMF_CODE.4m.fd", "OVMF_VARS.4m.fd")),
        ("aarch64", "aarch64", ("QEMU_EFI-pflash.raw", "vars-template-pflash.raw")),
    ):
        (tmp_path / directory).mkdir()
        for name in names:
            (tmp_path / directory / name).touch()
        monkeypatch.setitem(vm._FIRMWARES, arch, [(str(tmp_path / directory), *names)])
    assert vm.firmware(None, None, "x86_64_v2")[0].name == "OVMF_CODE.4m.fd"
    assert vm.firmware(None, None, "aarch64")[0].name == "QEMU_EFI-pflash.raw"
    monkeypatch.setitem(vm._FIRMWARES, "aarch64", [])
    with pytest.raises(RuntimeError, match=r"AAVMF \(edk2-aarch64\) is not installed"):
        vm.firmware(None, None, "aarch64")


@pytest.mark.usefixtures("unprepared_root")
def should_accelerate_the_vms_of_the_architecture_of_the_host_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "uname", lambda: os.uname_result(("Linux", "h", "6", "1", "x86_64")))
    assert (vm.default_accel("x86_64_v2"), vm.default_accel("aarch64")) == ("kvm", "tcg")
    code, output = xcraft("vm", "boot-iso", "--arch", "aarch64", "--accel", "kvm")
    assert code == 1, output
    assert "KVM only runs the VMs of the architecture of the host, x86_64: use --accel tcg" in output
    monkeypatch.setattr(os, "uname", lambda: os.uname_result(("Linux", "h", "6", "1", "aarch64")))
    assert vm.default_accel("x86_64_v2") == "tcg"


@pytest.mark.usefixtures("unprepared_root")
def should_accelerate_the_aarch64_vms_only_when_kvm_gives_them_el2(monkeypatch: pytest.MonkeyPatch) -> None:
    # an aarch64 host whose KVM is accessible, which cannot be here, the nested virtualization of its kernel, and QEMU
    monkeypatch.setattr(os, "uname", lambda: os.uname_result(("Linux", "h", "6", "1", "aarch64")))
    monkeypatch.setattr(os, "access", lambda *_: True)
    monkeypatch.setattr(vm, "_kernel_el2", lambda: True)
    monkeypatch.setattr(vm, "_qemu_version", lambda _: (10, 1))
    assert vm.default_accel("aarch64") == "kvm"
    monkeypatch.setattr(vm, "_qemu_version", lambda _: (10, 0))
    assert vm.default_accel("aarch64") == "tcg"
    monkeypatch.setattr(vm, "_qemu_version", lambda _: (10, 1))
    monkeypatch.setattr(vm, "_kernel_el2", lambda: False)
    assert vm.default_accel("aarch64") == "tcg"
    code, output = xcraft("vm", "boot-iso", "--arch", "aarch64", "--accel", "kvm")
    assert code == 1, output
    assert "KVM does not give the VMs EL2, which Xen runs at" in output


@pytest.fixture
def echo_disk(tmp_path: Path) -> Path:
    """Create a BIOS boot sector that emits READY and echoes UART and keyboard input to COM1."""
    code = b"\x31\xc0\x8e\xd8\xba\xf8\x03"
    for byte in b"\x1b[2J\x1b[HREADY\r\n":
        code += b"\xb0" + bytes([byte]) + b"\xee"
    code += bytes.fromhex(
        "ba fd 03 ec a8 01 74 07 ba f8 03 ec ee eb f1 b4 01 cd 16 74 eb b4 00 cd 16 ba f8 03 ee eb e1"
    )
    raw = tmp_path / "boot.raw"
    raw.write_bytes((code.ljust(510, b"\0") + b"\x55\xaa").ljust(16 * 2**20, b"\0"))
    disk = tmp_path / "guest.qcow2"
    subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", str(raw), str(disk)], check=True)
    return disk


def should_show_vm_help_outside_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCRAFT_PROJECT", str(tmp_path))
    code, output = xcraft("vm", "status", "--help")
    assert code == 0, output
    assert "QEMU status" in output


def should_require_a_project_for_vm_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCRAFT_PROJECT", str(tmp_path))
    code, output = xcraft("vm", "status")
    assert code == 1, output
    assert "No xcraft.toml" in output


def should_select_the_vm_before_or_after_the_subcommand(unprepared_root: Path, tmp_path: Path) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    for args, selected in {
        ("--vm-dir", str(before), "status"): before,
        ("status", "--vm-dir", str(after)): after,
        ("--vm-dir", str(before), "status", "--vm-dir", str(after)): after,
        ("--arch", "x86_64_v2", "logs", "there"): unprepared_root / ".xcraft/vm/x86_64_v2",
        ("logs", "there", "--arch", "x86_64_v2"): unprepared_root / ".xcraft/vm/x86_64_v2",
        # but after the command of the guest, whose options are its own
        ("ssh", "--vm-dir", str(after), "ls", "--vm-dir", "guest", "--help"): after,
    }.items():
        code, output = xcraft("vm", *args)
        assert code == 1
        assert f"No saved VM session in {selected}" in output
        assert "Installation can overwrite the disk" in output


def stop_vm(directory: Path) -> None:
    assert xcraft("vm", "stop", "--force", "--vm-dir", str(directory))[0] == 0
    for _ in range(100):
        if not vm.running(directory):
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"the VM of {directory} still runs 5s after xcraft vm stop")


@pytest.mark.skipif(not (shutil.which("qemu-system-x86_64") and shutil.which("qemu-img")), reason="needs QEMU")
def should_control_a_background_vm_and_collect_its_logs(unprepared_root: Path, tmp_path: Path, echo_disk: Path) -> None:
    directory = unprepared_root / ("long-session-name-" * 4)
    iso = tmp_path / "installer.iso"
    iso.write_bytes(bytes(2048))
    boot = [
        sys.executable, "-m", "xcraft", "vm", "boot-iso", "--iso", str(iso), "--bios", "--background", "--headless",
        "--accel", "tcg", "--memory", "512", "--cpus", "1", "--ssh-port", "0", "--disk", str(echo_disk),
        "--vm-dir", str(directory),
    ]  # fmt: skip
    started = subprocess.run(boot, capture_output=True, text=True, check=False, timeout=20)
    assert started.returncode == 0, started.stdout + started.stderr

    def control(*args: str) -> tuple[int, str]:
        return xcraft("vm", "--vm-dir", str(directory), *args)

    # started again from its disk, the echo one, without the ISO
    stop_vm(directory)
    start = [sys.executable, "-m", "xcraft", "vm", "--vm-dir", str(directory), "start", "--headless"]
    started = subprocess.run(start, capture_output=True, text=True, check=False, timeout=20)
    assert started.returncode == 0, started.stdout + started.stderr
    try:
        status = subprocess.run(
            [sys.executable, "-m", "xcraft", "vm", "--vm-dir", str(directory), "status", "--json"],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        assert json.loads(status.stdout)["status"] == "running"
        assert "-display none" in " ".join(json.loads(status.stdout)["command"])  # the window otherwise
        # for people: whether it runs, what it boots and how to log in, without the command of QEMU
        result, output = control("status")
        assert result == 0, output
        lines = output.splitlines()
        assert lines[0].split() == ["state", "running"]
        assert lines[2].split()[:3] == ["boots", "the", "disk"]
        assert "qemu-system" not in output
        result, output = control("console", "--wait", "READY", "--timeout", "10")
        assert result == 0, output
        assert "READY" in output
        assert control("text", "serial")[0] == 0
        result, output = control("console", "--wait", "serial", "--timeout", "5")
        assert result == 0, output
        assert control("text", "--physical", "--enter", "Keys_A+1")[0] == 0
        result, output = control("console", "--wait", "Keys_A+1", "--timeout", "5")
        assert result == 0, output
        assert control("key", "ctrl", "alt", "f2")[0] == 0
        for again in (boot, start):
            failed = subprocess.run(again, capture_output=True, text=True, check=False, timeout=20)
            assert failed.returncode != 0
            assert "already running" in failed.stdout + failed.stderr
        with vm.Monitor(directory):  # which serves one command at a time: running all the same
            failed = subprocess.run(start, capture_output=True, text=True, check=False, timeout=20)
            assert "already running" in failed.stdout + failed.stderr
        bundle = tmp_path / "diagnostics"
        result, output = control("logs", str(bundle))
        assert result == 0, output
        assert (bundle / "screen.png").read_bytes().startswith(b"\x89PNG")
        assert "Keys_A+1" in (bundle / "serial.log").read_text()
        assert (bundle / "session.json").exists()
        assert (bundle / "qemu.log").exists()
        assert "Keys_A+1" in (bundle / "console.txt").read_text()
        result, output = control("console", "--wait", "absent", "--timeout", "0.1")
        assert result != 0
        assert "READY" in output
        assert list(directory.glob("timeout-*/console.txt"))
        # a guest without ACPI ignores the power button: stopped at once after the timeout, with a warning
        result, output = control("stop", "--timeout", "1")
        assert result == 0, output
        assert "The guest did not shut down within 1s" in " ".join(output.split())
        assert not vm.running(directory)
    finally:
        stop_vm(directory)
    result, output = control("status", "--json")
    assert result == 0, output
    assert json.loads(output)["status"] == "stopped"
    assert control("status")[1].splitlines()[0].split() == ["state", "stopped"]
    with (directory / "launch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        failed = subprocess.run(start, capture_output=True, text=True, check=False, timeout=20)
        assert "another command is launching a VM" in failed.stdout + failed.stderr
    assert control("text", "no guest")[0] != 0
    bundle = tmp_path / "stopped-diagnostics"
    assert control("logs", str(bundle))[0] == 0
    assert (bundle / "serial.log").exists()


def should_not_stop_the_next_vm_of_a_directory_for_the_panic_of_the_previous_one(tmp_path: Path) -> None:
    # a VM whose panic is seen, which stops by itself before the rest of its message
    (tmp_path / "serial.log").write_text("Kernel panic - not syncing: test")
    with socket.socket(socket.AF_UNIX) as monitor, subprocess.Popen(["sleep", "1.5"]) as proc:
        # what the next VM would listen on
        monitor.bind(str(tmp_path / "qmp.sock"))
        monitor.listen()
        assert vm.wait(proc, tmp_path) == "guest-panic"
        monitor.settimeout(0)
        with pytest.raises(BlockingIOError):  # nobody connected, nor will
            monitor.accept()


def should_stop_a_vm_exiting_meanwhile(tmp_path: Path) -> None:
    # its QEMU closes the connection to the monitor before its greeting, then the monitor
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(tmp_path / "qmp.sock"))
        server.listen()
        exiting = threading.Thread(target=lambda: (server.accept()[0].close(), server.close()))
        exiting.start()
        vm.stop(tmp_path)
        exiting.join()


@pytest.mark.skipif(not (shutil.which("qemu-system-x86_64") and shutil.which("qemu-img")), reason="needs QEMU")
def should_destroy_the_vm_but_keep_a_given_disk(unprepared_root: Path, tmp_path: Path, echo_disk: Path) -> None:
    directory = unprepared_root / "test vm"
    iso = tmp_path / "installer.iso"
    iso.write_bytes(bytes(2048))
    boot = [
        sys.executable, "-m", "xcraft", "vm", "boot-iso", "--iso", str(iso), "--bios", "--background", "--headless",
        "--accel", "tcg", "--memory", "512", "--cpus", "1", "--ssh-port", "0", "--disk", str(echo_disk),
        "--vm-dir", str(directory),
    ]  # fmt: skip
    started = subprocess.run(boot, capture_output=True, text=True, check=False, timeout=20)
    assert started.returncode == 0, started.stdout + started.stderr
    destroy = [sys.executable, "-m", "xcraft", "vm", "--vm-dir", str(directory), "destroy"]
    try:
        # asked first: nothing changes without a yes
        kept = subprocess.run(destroy, input="n\n", capture_output=True, text=True, check=False, timeout=20)
        assert kept.returncode == 1, kept.stdout + kept.stderr
        assert vm.running(directory)
        # and failing clearly with nothing to answer, rather than aborting
        unanswered = subprocess.run(destroy, input="", capture_output=True, text=True, check=False, timeout=20)
        assert unanswered.returncode == 1, unanswered.stdout + unanswered.stderr
        assert "No confirmation received. Kept the VM" in unanswered.stdout + unanswered.stderr
        assert f"xcraft vm --vm-dir '{directory}' destroy --yes" in unanswered.stderr
        assert "xcraft vm destroy --yes" not in unanswered.stderr
        assert f"The disk at {echo_disk} will be kept." in unanswered.stdout
        assert vm.running(directory)
        # nor while another command launches it
        with (directory / "launch.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            refused = subprocess.run([*destroy, "--yes"], capture_output=True, text=True, check=False, timeout=20)
        assert refused.returncode == 1, refused.stdout + refused.stderr
        assert "another command is launching a VM" in refused.stdout + refused.stderr
        assert vm.running(directory)
        destroyed = subprocess.run([*destroy, "--yes"], capture_output=True, text=True, check=False, timeout=20)
        assert destroyed.returncode == 0, destroyed.stdout + destroyed.stderr
        assert destroyed.stdout == f"Deleted the VM session. Kept the disk at {echo_disk}\n"
    finally:
        if directory.exists() and vm.running(directory):
            stop_vm(directory)
    assert not directory.exists()
    assert echo_disk.exists()  # given with --disk, out of the directory
    code, output = xcraft("vm", "--vm-dir", str(directory), "destroy", "--yes")
    assert code == 1, output
    assert "No saved VM session" in output


def should_skip_ssh_ports_in_use() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        # after those in use, like by another VM
        assert not vm.port_free(port)
        assert vm.free_port(port) > port


def should_take_the_ssh_port_of_a_vm_just_stopped() -> None:
    # QEMU closes the connections of ssh first, which leaves them in TIME_WAIT
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as client:
            server.accept()[0].close()
            assert client.recv(1) == b""
        assert not vm.port_free(port)
    assert vm.port_free(port)


def should_refuse_an_ssh_port_in_use(unprepared_root: Path, tmp_path: Path) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        # before making anything
        iso = tmp_path / "installer.iso"
        iso.write_bytes(bytes(2048))
        code, output = xcraft("vm", "boot-iso", "--iso", str(iso), "--bios", "--accel", "tcg", "--ssh-port", str(port))
        assert code == 2, output
        assert f"Local port {port} is in use" in " ".join(output.split())
        assert not (unprepared_root / ".xcraft").exists()


def should_tell_the_vm_commands_without_the_options_of_the_default_session(
    unprepared_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(display.console, "width", 500)  # the paths on one line
    monkeypatch.setenv("XCRAFT_ARCH", "x86_64_v2")  # the default session, whatever the host's architecture

    def shown(root: Path, arch: str) -> list[str]:
        session = vm.Session(pid=0, arch=arch, disk=root / "disk.qcow2", iso=None, ssh_port=2222, command=[])
        with display.console.capture() as captured:
            show(root, session)
        return captured.get().splitlines()

    sessions = unprepared_root.resolve() / ".xcraft/vm"
    assert shown(sessions / "x86_64_v2", "x86_64_v2") == [
        "control: xcraft vm status",
        "ssh, when enabled in the guest: xcraft vm ssh, or ssh -p 2222 root@127.0.0.1",
    ]
    assert shown(sessions / "aarch64", "aarch64")[0] == "control: xcraft vm --arch aarch64 status"
    assert shown(tmp_path, "x86_64_v2")[0] == f"control: xcraft vm --vm-dir {tmp_path} status"


def should_show_why_qemu_failed(tmp_path: Path) -> None:
    # like QEMU failing to forward the SSH port: what it says last
    error = "qemu-system-x86_64: -nic user: Could not set up host forwarding rule"
    command = ["sh", "-c", f"echo starting >&2; echo '{error}' >&2; exit 1"]
    session = vm.Session(pid=0, arch="x86_64_v2", disk=tmp_path / "disk", iso=None, ssh_port=0, command=command)
    with pytest.raises(RuntimeError, match=f"^QEMU exited with 1: {error}$"):
        vm.launch(tmp_path, session)


def should_tell_the_outcome_of_an_unattended_installation_from_its_log() -> None:
    log = (
        "INFO     [2026-11-24 19:09:20] ran ['chroot', '/tmp/root', 'dracut', '-f']; rc 0\n"
        "INFO     [2026-11-24 19:09:21] INSTALL FAILED.\n"
        "INFO     [2026-11-24 19:09:21] A fatal exception occurred:\n"
        "INFO     [2026-11-24 19:09:21] Traceback (most recent call last):\n"
        '  File "/opt/xensource/installer/backend.py", line 1011, in prepFallback\n'
        "    shutil.copyfile(src, dst)\n"
        "FileNotFoundError: [Errno 2] No such file or directory: '/tmp/root/boot/xen-4.21.2-3.gz'\n"
        "\n"
        "During handling of the above exception, another exception occurred:\n"
        "INFO     [2026-11-24 19:09:42] An unrecoverable error has occurred.\n"
    )
    failed = vm.installation_failure(log)
    assert failed is not None
    assert failed.startswith("the installation failed:\nINFO     [2026-11-24 19:09:21] INSTALL FAILED.")
    assert failed.endswith("No such file or directory: '/tmp/root/boot/xen-4.21.2-3.gz'")
    assert vm.installation_failure("INFO     The installation completed successfully.\n") is None
    # to the first exception, without a module, like the installer's own
    log = (
        "INFO     INSTALL FAILED.\nTraceback (most recent call last):\nException: The disk appears to be in use\nmore\n"
    )
    assert (vm.installation_failure(log) or "").endswith("\nException: The disk appears to be in use")
    # an installer stopped before either, like by a crash
    assert vm.installation_failure("INFO     Starting actual installation\n") == (
        "The installer log reports neither success nor failure."
    )


@pytest.mark.parametrize(
    "panic", [b"[    1.55] Kernel panic - not syncing: Attempted to kill init!", b"(XEN) Panic on CPU 0:"]
)
def should_stop_a_vm_whose_serial_console_shows_a_panic(tmp_path: Path, panic: bytes) -> None:
    # pvpanic does not tell those of dom0, which hangs, nor of Xen, which reboots like the installer
    log = tmp_path / "serial.log"
    log.write_bytes(b"booting\n" + panic[:10])
    panicked, done = threading.Event(), threading.Event()
    watch = threading.Thread(target=vm._stop_on_panic, args=(tmp_path, panicked, done))
    watch.start()
    time.sleep(1.5)
    assert not panicked.is_set()
    with log.open("ab") as output:
        output.write(panic[10:] + b"\n")  # its message cut in two by the reads
    watch.join(timeout=10)
    assert panicked.is_set()
    # until done only
    panicked.clear()
    log.write_bytes(b"booting\n")
    watch = threading.Thread(target=vm._stop_on_panic, args=(tmp_path, panicked, done))
    watch.start()
    done.set()
    watch.join(timeout=10)
    assert not watch.is_alive()
    assert not panicked.is_set()
