"""Put the pinned upstream binary packages of an architecture in a directory, from the store of the pinned RPMs.

Run natively, as root, in the base image, with the repositories of the architecture, by xcraft.buildenv.pinned, with
the input file, the store, mounted on /store, and the directory, in it: each RPM missing in /store/rpms/, by its
SHA-256 and its file name, of its name, version and architecture, is downloaded, and kept there only when it has the
SHA-256 of its pin; the directory has them all, hard-linked, for xcraft to make a repository of. Nothing is kept of a
package of other contents, or missing: the repositories do not have the pinned ones anymore.

Without the directory, for the upstream copy of xcraft.buildenv.upstream_copy, those the repositories have are
downloaded into the store, even in place of damaged ones, and the others only reported.
"""

import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

import dnf
import dnf.rpm

STORE = Path("/store")


def pinned_rpm(name: str, pin: dict[str, str]) -> Path:
    """Return the path of the RPM of the pinned package `name` in the store."""
    return STORE / "rpms" / pin["sha256"] / f"{name}-{pin['evr'].split(':')[-1]}.{pin['arch']}.rpm"


def sha256(path: Path) -> str:
    """Return the SHA-256 of the file `path`."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def download(arch: str, pins: dict[str, dict[str, str]], *, partial: bool = False) -> None:
    """Download the pinned RPMs `pins` of `arch` into the store, checked against their SHA-256: those the repositories
    have only, if `partial`, reporting the others.
    """
    base = dnf.Base()
    base.conf.read()
    base.conf.substitutions["arch"] = arch
    base.conf.substitutions["basearch"] = dnf.rpm.basearch(arch)
    base.read_all_repos()
    base.fill_sack(load_system_repo=False)
    wanted, problems = [], []
    for name, pin in sorted(pins.items()):
        nevra = f"{name}-{pin['evr']}.{pin['arch']}"
        found = base.sack.query().available().filter(name=name, evr=pin["evr"], arch=pin["arch"]).run()
        same = [p for p in found if p.chksum and p.chksum[1].hex() == pin["sha256"]]
        if same:
            wanted.append(same[0])
        elif found:
            other = c[1].hex() if (c := found[0].chksum) else "unknown"
            problems.append(
                f"{nevra}: the repositories have other contents, {other}, than pinned, "
                f"{pin['sha256']}: xcraft lock --update {pin['source']} pins them"
            )
        else:
            problems.append(f"{nevra}: pinned, but in no repository anymore")
    if problems and not partial:
        sys.exit("the pinned packages cannot be downloaded:\n" + "\n".join(problems))
    sys.stdout.write("".join(f"{p}\n" for p in problems))
    base.download_packages(wanted)
    for package in wanted:
        path, pin = Path(package.localPkg()), pins[package.name]
        if sha256(path) != pin["sha256"]:
            sys.exit(f"{package}: downloaded with other contents than pinned, {pin['sha256']}")
        rpm = pinned_rpm(package.name, pin)
        rpm.parent.mkdir(parents=True, exist_ok=True)
        # unique: the containers of other commands have the same PIDs
        part = rpm.with_name(f".{rpm.name}.{secrets.token_hex(8)}")
        part.write_bytes(path.read_bytes())
        part.chmod(0o444)
        part.rename(rpm)


def main() -> None:
    """Put the pinned packages of the input file in the directory, downloaded when missing in the store."""
    data = json.loads(Path(sys.argv[1]).read_text())
    (STORE / "rpms").mkdir(parents=True, exist_ok=True)
    pins = data["pins"]
    if len(sys.argv) < 3:  # noqa: PLR2004, without the directory
        download(data["arch"], pins, partial=True)
        return
    if missing := {n: p for n, p in pins.items() if not pinned_rpm(n, p).exists()}:
        download(data["arch"], missing)
    directory = STORE / sys.argv[2]
    directory.mkdir(parents=True)
    for name, pin in pins.items():
        os.link(pinned_rpm(name, pin), directory / pinned_rpm(name, pin).name)


if __name__ == "__main__":
    main()
