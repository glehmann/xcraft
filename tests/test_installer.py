"""Real ISOs of the test project, with its iso/ and the hook there, made in the build environment and booted with
QEMU.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest
from pydantic import JsonValue, TypeAdapter

from tests import ARCH, TOML, commit_base, git, xcraft
from xcraft.buildenv import repodata
from xcraft.commands.iso import made_netinstall
from xcraft.machines import vm
from xcraft.project import Project
from xcraft.signing import dev_signer, signed_by

pytestmark = [
    pytest.mark.skipif(ARCH != "x86_64_v2", reason="the ISOs are for x86_64"),
    pytest.mark.skipif(not shutil.which("bsdtar"), reason="needs bsdtar, to read the ISOs"),
]

# a kernel and systemd, which runs the installer of iso/installimg/, and grub, for UEFI, from the snapshot
INSTALLER = 'installer = ["kernel-core", "systemd"]\n'
GRUB = '"grub2-efi-x64-cdboot", "grub2-efi-x64-modules"'


@pytest.fixture
def root(root: Path) -> Path:
    # the root filesystems of the installer, by what they install, once for all the tests, and the next sessions
    (kept := Path(os.environ["XCRAFT_TEST_SHARED"]) / "installroots").mkdir(exist_ok=True)
    (root / ".xcraft/cache/installroots").symlink_to(kept)
    (root / "xcraft.toml").write_text(f'{TOML}{INSTALLER}packages = ["with-deps"]\n\n[publish]\nextra = [{GRUB}]\n')
    return root


def made_iso(root: Path) -> Path:
    """Make the ISO of the checkout, signed by the developer's key, and return it."""
    code, output = xcraft("iso", "--output", str(root / "toy.iso"))
    assert code == 0, output
    # from a snapshot without the source packages, which it does not have
    assert not (root / ".xcraft/publish/base/Source").exists()
    # signed once made, with its detached signature next to it
    signer = dev_signer(Project.find())
    assert signer
    assert signed_by(signer.public_key(), signer.key, root / "toy.iso", root / "toy.iso.asc")
    return root / "toy.iso"


def packages(iso: Path) -> list[str]:
    """Return the packages of the repository of `iso`."""
    listing = subprocess.run(["bsdtar", "-tf", iso], capture_output=True, text=True, check=True).stdout.split()
    return sorted(f.removeprefix("Packages/") for f in listing if f.startswith("Packages/") and f.endswith(".rpm"))


def booted(root: Path, *args: str) -> tuple[int, str, str]:
    """Boot the ISO of the checkout with xcraft vm boot-iso, and return its exit code, its output, and the serial
    console.
    """
    accel = vm.default_accel(ARCH) if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
    vm_dir = root / "vm"
    shutil.rmtree(vm_dir, ignore_errors=True)
    code, output = xcraft(
        "vm", "boot-iso", "--headless", "--accel", accel, "--memory", "2048", "--cpus", "2", "--ssh-port", "0",
        "--disk-size", "1G", "--vm-dir", str(vm_dir), *args,
    )  # fmt: skip
    return code, output, (vm_dir / "serial.log").read_bytes().decode(errors="replace")


def installer_line(root: Path, *args: str) -> str:
    """Boot the ISO of the checkout with xcraft vm boot-iso, and return what its installer showed, before asking to
    reboot.
    """
    code, output, log = booted(root, *args)
    assert code == 0, output
    assert "✓ the installer finished and asked to reboot: xcraft vm start boots the installed system" in " ".join(
        output.split()
    )
    # up to a message of the kernel printed right after it, on the same console
    found = re.search(r"^toy installer of .*?(?=\[ *\d+\.\d+\]|\r?$)", log, re.MULTILINE)
    assert found, log
    return found[0]


@pytest.mark.skipif(not shutil.which("qemu-system-x86_64"), reason="needs QEMU")
def should_boot_the_installer_with_uefi_and_bios(root: Path) -> None:
    iso = made_iso(root)
    listing = subprocess.run(["bsdtar", "-tf", iso], capture_output=True, text=True, check=True).stdout.split()
    assert {"install.img", "boot/vmlinuz", "boot/efiboot.img", "boot/isolinux/isolinux.bin"} <= set(listing)
    assert "EFI/BOOT/efiboot.cfg" not in listing
    assert [p.split("-1.0-")[0] for p in packages(iso)] == ["with-deps"]
    hooked = subprocess.run(["bsdtar", "-xOf", iso, "toy-hook.json"], capture_output=True, check=True).stdout
    assert json.loads(hooked) == {"netinstall": False, "signed": True}
    assert iso.read_bytes()[0x8028:0x8048].rstrip() == b"TOY_1_0"  # the volume id of the primary volume descriptor
    # with the files its network repository needs, kept with it for the publications
    [repository] = (root / ".xcraft/cache/isos" / ARCH).glob("*/repository")
    assert sorted(p.name for p in repository.iterdir()) == [".treeinfo", "RPM-GPG-KEY-toy"]
    assert (repository / "RPM-GPG-KEY-toy").read_bytes() == subprocess.run(
        ["bsdtar", "-xOf", iso, "RPM-GPG-KEY-toy"], capture_output=True, check=True
    ).stdout
    # the ISO of the checkout, cached: with UEFI, with kernel arguments added in GRUB's editor, and with BIOS
    assert installer_line(root, "--kernel-args", "xcraft.test=1") == (
        "toy installer of toy 1.0: BOOT_IMAGE=/boot/vmlinuz console=ttyS0 xcraft.test=1"
    )
    assert installer_line(root, "--bios") == (
        "toy installer of toy 1.0: BOOT_IMAGE=/boot/vmlinuz initrd=/install.img console=ttyS0"
    )
    # then its disk booted, in the same QEMU, which ejected the ISO, once the installer asked to reboot
    code, output, log = booted(root, "--bios", "--start")
    assert code == 0, output
    assert "✓ the installer finished and asked to reboot: starting the installed system" in " ".join(output.split())
    assert "toy installer of toy 1.0" in log
    code, output = xcraft("vm", "--vm-dir", str(root / "vm"), "status", "--json")
    assert (code, json.loads(output)["status"], json.loads(output)["iso"]) == (0, "running", None), output
    with vm.Monitor(root / "vm") as monitor:
        drives = TypeAdapter(list[dict[str, JsonValue]]).validate_python(monitor.execute("query-block"))
    assert [d.get("inserted") for d in drives if d.get("device") == "cdrom"] == [None], drives
    assert xcraft("vm", "--vm-dir", str(root / "vm"), "stop", "--force")[0] == 0
    # an installer which powers off rather than asking to reboot fails
    code, output, _ = booted(root, "--kernel-args", "xcraft.poweroff")
    assert code == 1
    assert "✗ the guest powered off, rather than the installer asking to reboot: see" in " ".join(output.split())


def should_have_the_builds_of_the_main_branch_and_the_development_ones_of_the_changed_packages(root: Path) -> None:
    (root / "xcraft.toml").write_text(
        f'{TOML}{INSTALLER}packages = ["with-deps", "trivial"]\n\n[publish]\nextra = [{GRUB}]\n'
    )
    commit_base(root)
    assert xcraft("build")[0] == 0
    git(root, "checkout", "-qb", "feature")

    def change(name: str) -> None:
        spec = root / f"base/{name}/{name}.spec"
        spec.write_text(spec.read_text().replace("%install\n", "%install\necho changed\n"))

    change("with-deps")
    assert packages(made_iso(root)) == [
        "trivial-1.0-1+b1.xcpng8.99.noarch.rpm", "with-deps-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm",
    ]  # fmt: skip
    # a partial one: trivial built only, with-deps kept as it was built, against the previous trivial
    change("trivial")
    code, output = xcraft("iso", "trivial")
    assert code == 0, output
    assert re.findall(r"^✓ (\S+) built", output, re.MULTILINE) == ["trivial"], output
    assert "partial snapshot: using earlier cached builds for with-deps" in output
    assert "hint: with-deps is built against trivial and not rebuilt: xcraft build before committing" in output
    assert packages(next((root / ".xcraft/iso").glob("*-partial.iso"))) == [
        "trivial-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm", "with-deps-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm",
    ]  # fmt: skip


def should_serve_the_repository_of_the_netinstall_iso_to_the_vm(root: Path) -> None:
    iso, repository = made_netinstall(Project.find(), "dev", None)
    assert iso.name.endswith("-netinstall.iso"), iso
    assert packages(iso) == []
    server = vm.served_directory(repository)
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"

        def served(path: str) -> bytes:
            with urllib.request.urlopen(f"{url}/{path}") as response:  # noqa: S310, of the test
                return bytes(response.read())

        # what the installer reads: .treeinfo, the keys it names, the signed metadata and the packages
        assert b"key1 = RPM-GPG-KEY-toy" in served(".treeinfo")
        assert served("RPM-GPG-KEY-toy").startswith(b"-----BEGIN PGP PUBLIC KEY BLOCK-----")
        assert served("repodata/repomd.xml.asc")
        entries = repodata.read(repository)
        assert entries
        for pkgid, entry in entries.items():
            assert hashlib.sha256(served(repodata.location(entry))).hexdigest() == pkgid
    finally:
        server.shutdown()
    # nor without the session of xcraft vm boot-iso, which serves it while the VM runs
    code, output = xcraft("vm", "boot-iso", "--netinstall", "--background")
    assert code == 2
    assert "not with --background" in " ".join(output.replace("│", "").split())
