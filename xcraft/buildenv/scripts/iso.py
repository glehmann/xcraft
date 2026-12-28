"""Make the tree of the installation ISO from a snapshot of the distribution, with the hook of the project.

Run as root in the build environment, with the tools making the ISO installed: ``iso.py <config>``. The config is a
JSON object of ``snapshot``, the binaries of the snapshot for the architecture, ``templates``, the files of the ISO,
of install.img, and the hook, ``tree``, the directory to make, ``installer`` and ``packages`` (see
xcraft.project.Iso), ``netinstall``, ``signed``, ``keys``, the files of the keys: ours first, when signed, then
those of the repositories, the ``name`` and ``version`` of the distribution, and ``roots``, the cache of the root
filesystems of install.img before the hook, see installed_root(). The tree gets the owner of the config,
even when it fails.

The hook, ``hook <stage> <dir> <hook.json>``, makes what is particular to the distribution: ``installimg``, on the root
of install.img, before its modules are indexed and it is archived, then ``tree``, on the tree of the ISO, before
efiboot.img is made of its EFI/, with each efiboot.cfg there for grub.cfg. hook.json is the config, with ``rpms``,
the files of the latest packages of the snapshot by name.

The ISO is of the architecture ``arch`` of the config, x86_64 or aarch64, see EFI. Its EFI boot loader is the hook's,
EFI/BOOT/BOOTX64.EFI or BOOTAA64.EFI, or else grub's image for CDs and its modules, from the snapshot. On x86 only, it
also has isolinux, for the BIOS, and memtest86+, both from the build environment.

The config has ``forcearch`` when that architecture is not the build environment's, like aarch64 on x86_64. Only the
scriptlets of the packages installed in the root of install.img are then emulated, by binfmt_misc and qemu-user, like
the builds of other architectures: the rest handles the files natively.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import IO

# out of the build environment, for the tests of the helpers, without dnf
# pyright: reportPossiblyUnboundVariable=false
with contextlib.suppress(ImportError):
    import dnf

SYSLINUX = Path("/usr/share/syslinux")
MEMTEST = Path("/usr/lib64/memtest86+")
EFI = {"x86_64": ("x64", "x86_64-efi"), "aarch64": ("aa64", "arm64-efi")}
"""The names of grub's packages, images and modules of the UEFI of each architecture, when the hook gives no EFI boot
loader: its EFI architecture, like in grub2-efi-x64-cdboot, gcdx64.efi and BOOTX64.EFI, and the directory of its
modules."""


def sh(
    *args: str | Path, cwd: Path | None = None, stdin: IO[bytes] | None = None, stdout: IO[bytes] | int | None = None
) -> None:
    """Run a command, failing when it fails."""
    subprocess.run(args, check=True, cwd=cwd, stdin=stdin, stdout=stdout)


def resolver(packages: list[str] | None = None) -> dnf.Base:
    """Return a dnf base of the snapshot alone, on an empty system, with `packages`, if given, even none, resolved."""
    base = dnf.Base()
    base.conf.read()
    if forcearch := config.get("forcearch"):  # like dnf --forcearch
        base.conf.substitutions["arch"] = forcearch
        base.conf.substitutions["basearch"] = dnf.rpm.basearch(forcearch)
    base.conf.installroot = tempfile.mkdtemp()
    base.conf.cachedir = tempfile.mkdtemp()  # see installable.py
    base.conf.install_weak_deps = False
    base.repos.add_new_repo("snapshot", base.conf, baseurl=[f"file://{snapshot}"])
    base.fill_sack(load_system_repo=False)
    for name in packages or []:
        base.install(name)
    if packages is not None:
        base.resolve()
    return base


def extract(package: str, *patterns: str) -> Path:
    """Return a directory with the files of `package` matching `patterns`."""
    dest = Path(tempfile.mkdtemp())
    rpm2cpio = subprocess.Popen(["rpm2cpio", rpms[package]], stdout=subprocess.PIPE)
    sh("cpio", "-idm", "--quiet", *patterns, stdin=rpm2cpio.stdout, cwd=dest)
    if rpm2cpio.wait():
        sys.exit(f"cannot extract {rpms[package]}")
    return dest


def one(directory: Path, pattern: str) -> Path:
    """Return the only file of `directory` matching `pattern`."""
    found = sorted(directory.glob(pattern))
    if len(found) != 1:
        sys.exit(f"Expected exactly one match for {pattern} in {directory}. Found: {[f.name for f in found]}")
    return found[0]


def hook(stage: str, directory: Path) -> None:
    """Run the hook of the project at `stage`, on `directory`."""
    sh(templates / "hook", stage, directory, tree.parent / "hook.json")


def copy_templates(src: Path, dest: Path, *, symlinks: bool) -> None:
    """Copy the templates `src` into `dest` with the modes git keeps, which their key has: 0755 for the directories
    and the executable files, 0644 for the others, whatever the umask of the checkout.
    """
    shutil.copytree(src, dest, symlinks=symlinks, dirs_exist_ok=True)
    for path in src.rglob("*"):
        if not path.is_symlink():
            (dest / path.relative_to(src)).chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)


def resolved(path: Path, root: Path) -> Path:
    """Return the file `path`, in the filesystem `root`, is, as with `root` as /: absolute links are from it, and none
    leaves it. A link in a loop is returned as is: it does not exist.
    """
    parts, found, links = list(path.relative_to(root).parts[::-1]), root, 0
    while parts:
        part = parts.pop()
        if part == "..":
            found = found.parent if found != root else root
        elif (found / part).is_symlink():
            if (links := links + 1) > 40:  # noqa: PLR2004, like Linux
                return path
            link = (found / part).readlink()
            found = root if link.is_absolute() else found
            parts += [p for p in link.parts[::-1] if p != link.anchor]
        else:
            found /= part
    return found


def prune_firmware(root: Path) -> None:
    """Remove the firmware files no driver names: the root filesystem would get too large to boot."""
    modules = [str(m) for m in (root / "usr/lib/modules").rglob("*.ko*") if m.is_file()]
    names = subprocess.run(
        ["xargs", "-0", "modinfo", "--field", "firmware"],
        input="\0".join(modules), capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    used = "\n".join(sorted({Path(name).name for name in names.split()}))

    def named(f: Path) -> bool:
        # like create-install-image: when its name is part of one of those named by the drivers
        return f.name.removesuffix(".xz").removesuffix(".zst") in used

    firmware = root / "usr/lib/firmware"
    targets = {resolved(f, root) for f in firmware.rglob("*") if f.is_symlink() and named(f)}
    for f in firmware.rglob("*"):
        if f.is_file() and not f.is_symlink() and not named(f) and resolved(f, root) not in targets:
            f.unlink()
    for f in firmware.rglob("*"):
        if f.is_symlink() and not resolved(f, root).exists():
            f.unlink()


def kernel(root: Path) -> Path:
    """Return the kernel of the installer's root filesystem `root`, from its package, as scriptlets may remove it, like
    host-installer's: in the directory of its modules, like AlmaLinux's, or else in /boot.
    """
    query = ["rpm", f"--root={root}", "-qa", "--qf", "[%{=NAME} %{FILENAMES}\n]"]
    files = [
        line.split(" ", 1)
        for line in subprocess.run(query, capture_output=True, text=True, check=True).stdout.splitlines()
    ]
    found = [f for f in files if re.fullmatch(r"(/usr)?/lib/modules/[^/]+/vmlinuz", f[1])] or [
        f for f in files if re.fullmatch(r"/boot/vmlinuz-[^/]*[0-9]", f[1])
    ]
    if len(found) != 1:
        sys.exit(f"Expected exactly one kernel in install.img. Found: {found}")
    name, path = found[0]
    return extract(name, f".{path}") / path.lstrip("/")


def installed_root(root: Path) -> None:
    """Install the installer's packages in `root`, without the firmware files no driver names, or extract them from
    the cache of the roots, `roots` in the config, by the packages they install: the same while only the packages of
    the ISO change, or our packages the hook adds.
    """
    installed = resolver(config["installer"]).transaction.install_set
    key = hashlib.sha256(
        json.dumps([
            Path(__file__).read_text(), config["installer"],
            sorted(f"{p.location} {p.chksum}" for p in installed),
        ]).encode()
    ).hexdigest()  # fmt: skip
    cached = Path(config["roots"]) / f"{key}.tar.zst"
    if cached.exists():
        sh("tar", "-I", "zstd", "--numeric-owner", "-xf", cached, "-C", root)
        return
    cache = tempfile.mkdtemp()  # a cache of its own, see installable.py
    sh(
        "dnf", "-q", "-y", f"--installroot={root}", "--disableplugin=*", "--disablerepo=*",
        f"--repofrompath=snapshot,{snapshot}", f"--releasever={dnf.rpm.detect_releasever('/')}",
        # the packages are checked when the snapshot is made
        "--setopt=snapshot.gpgcheck=0", "--setopt=install_weak_deps=False", "--setopt=tsflags=nodocs",
        f"--setopt=cachedir={cache}", f"--setopt=system_cachedir={cache}",
        *([f"--forcearch={config['forcearch']}"] if config.get("forcearch") else []),
        "install", *config["installer"],
    )  # fmt: skip
    for path in ("var/lib/dnf", "var/cache/dnf"):
        shutil.rmtree(root / path, ignore_errors=True)
    for f in (root / "usr").rglob("*.py[co]"):
        f.unlink()
    prune_firmware(root)
    # named uniquely in the cache: a container of another command has the same PIDs
    with tempfile.NamedTemporaryFile(dir=cached.parent, prefix=f".{cached.name}.", delete=False) as f:
        partial = Path(f.name)
    sh("tar", "-I", "zstd -q -T0", "--numeric-owner", "-cf", partial, "-C", root, ".")
    owner = Path(sys.argv[1]).stat()  # like the tree, see give_back()
    os.chown(partial, owner.st_uid, owner.st_gid)
    partial.rename(cached)  # whole, for another command at the same time


def install_img(dest: Path) -> None:
    """Make the installer's root filesystem, as a cpio archive compressed with zstd, and copy its kernel to
    boot/vmlinuz.
    """
    root = Path(tempfile.mkdtemp())
    installed_root(root)
    (root / "init").symlink_to("/sbin/init")
    copy_templates(templates / "installimg", root, symlinks=True)
    hook("installimg", root)
    for version in (root / "usr/lib/modules").iterdir():
        sh("depmod", "-a", "-b", root, version.name)
    shutil.copy2(kernel(root), tree / "boot/vmlinuz")
    with dest.open("wb") as out:
        sh("bash", "-o", "pipefail", "-c",
           "find . -print0 | LC_ALL=C sort -z | cpio -o -0 -H newc --quiet --reproducible | zstd -q -T0",
           cwd=root, stdout=out)  # fmt: skip
    shutil.rmtree(root)


def efiboot() -> None:
    """Make the FAT image the UEFI firmwares boot from, of the EFI/ of the tree, with each efiboot.cfg for grub.cfg,
    which the tree then no longer has.
    """
    efi = Path(tempfile.mkdtemp()) / "EFI"
    shutil.copytree(tree / "EFI", efi)
    for cfg in efi.rglob("efiboot.cfg"):
        cfg.replace(cfg.with_name("grub.cfg"))
        (tree / cfg.relative_to(efi.parent)).unlink()
    image = tree / "boot/efiboot.img"
    size = sum(f.stat().st_size + 4096 for f in efi.rglob("*") if f.is_file()) // 1024 + 1024
    sh("mkfs.fat", "-C", "-n", "EFIBOOT", image, str(size), stdout=subprocess.DEVNULL)
    sh("mcopy", "-s", "-i", image, efi, "::/")
    shutil.rmtree(efi.parent)


def give_back() -> None:
    """Give what was made to the owner of the config, even on errors: the host could not remove what root owns."""
    owner = Path(sys.argv[1]).stat()
    for path in [tree.parent / "hook.json", tree, *tree.rglob("*")]:
        if path.is_symlink() or path.exists():
            os.lchown(path, owner.st_uid, owner.st_gid)


if __name__ == "__main__":
    config = json.loads(Path(sys.argv[1]).read_text())
    snapshot, templates, tree = Path(config["snapshot"]), Path(config["templates"]), Path(config["tree"])
    rpms = {p.name: str(snapshot / p.location) for p in resolver().sack.query().available().latest()}
    (tree.parent / "hook.json").write_text(json.dumps({**config, "rpms": rpms}))
    atexit.register(give_back)
    shutil.rmtree(tree, ignore_errors=True)
    copy_templates(templates / "tree", tree, symlinks=False)
    boot = tree / "boot"
    boot.mkdir(exist_ok=True)
    install_img(tree / "install.img")
    arch = config["arch"].removesuffix("_v2")
    if arch == "x86_64":
        shutil.copy2(MEMTEST / "memtest86+x64.bin", boot / "memtest.bin")
        shutil.copy2(MEMTEST / "memtest86+x64.efi", boot)
        (boot / "isolinux").mkdir(exist_ok=True)
        for name in ("isolinux.bin", "ldlinux.c32", "libcom32.c32", "libutil.c32", "menu.c32"):
            shutil.copy2(SYSLINUX / name, boot / "isolinux")
    if not config["netinstall"]:
        packages = tree / "Packages"
        packages.mkdir()
        for p in resolver(config["packages"]).transaction.install_set:
            shutil.copy2(snapshot / p.location, packages)
        # with gzip, which older installers read, rather than the zstd of newer createrepo_c
        sh("createrepo_c", "-q", "--compatibility", tree)
    hook("tree", tree)
    # without the EFI boot loader of the hook, grub's image for CDs, which reads its configuration, grub.cfg of the
    # templates or the hook, and its modules in /EFI/BOOT
    efi_arch, modules = EFI[arch]
    efi = tree / "EFI/BOOT"
    if not (efi / f"BOOT{efi_arch.upper()}.EFI").exists():
        efi.mkdir(parents=True, exist_ok=True)
        cdboot = extract(f"grub2-efi-{efi_arch}-cdboot", f"*/gcd{efi_arch}.efi") / "boot/efi/EFI"
        shutil.copy2(one(cdboot, f"*/gcd{efi_arch}.efi"), efi / f"BOOT{efi_arch.upper()}.EFI")
        shutil.copytree(
            extract(f"grub2-efi-{efi_arch}-modules", "./usr/lib/grub/*") / "usr/lib/grub" / modules, efi / modules
        )
    efiboot()
