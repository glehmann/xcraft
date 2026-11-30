"""Synchronize the directories of the sources of a package linked to its source tree with its archive, before
rpmbuild.

Run in the build environment, out of the root, before each rpmbuild of a build tree, with the spec on its input as
rpmspec -P parses it in the root, with the macros of its packages, like rpmbuild: ``sync.py < <parsed spec>``. The
directories are those of the %setup of the %prep xcraft.packaging.links rewrote, of the branches of its %if taken,
which its MARK lines name, with the archive. The files of the archive a directory has with other contents, or other
modes, or misses, are written; the others keep their times, so that the build in the directory, kept from the previous
one, makes only what changed, like a build in the tree. The files of the previous archive it does not have anymore are
removed, as listed next to the directory: what the builds made stays.
"""

import json
import os
import shutil
import sys
import tarfile
from pathlib import Path

MARK = ": xcraft sync "
"""The start of the line of %prep naming the archive and the directory to synchronize with it, see
xcraft.packaging.links."""


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.is_symlink() or path.exists():
        path.unlink()


def _synced(archive: tarfile.TarFile, member: tarfile.TarInfo, path: Path) -> bool:
    """Make `path` the file or link `member` of `archive`, unless it is already, and return whether it was not."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if member.issym():
        if path.is_symlink() and path.readlink() == Path(member.linkname):
            return False
        _remove(path)
        path.symlink_to(member.linkname)
        return True
    if not (content := archive.extractfile(member)):
        return False
    data, mode = content.read(), 0o755 if member.mode & 0o100 else 0o644
    written = path.is_symlink() or not path.is_file() or path.stat().st_size != len(data) or path.read_bytes() != data
    if written:
        _remove(path)
        path.write_bytes(data)
    if path.stat().st_mode & 0o777 != mode:
        path.chmod(mode)
    return written


def _sync(archive_path: str) -> None:
    """Synchronize the current directory with the archive `archive_path`."""
    listing = Path("..") / f".xcraft-sync-{Path.cwd().name}.json"
    previous = set(json.loads(listing.read_text())) if listing.exists() else set()
    written = 0
    with tarfile.open(archive_path) as archive:
        members = [
            (name, member)
            for member in archive.getmembers()
            if (name := os.path.normpath(member.name)) not in (".", "pax_global_header")
            and not name.startswith(("/", ".."))
        ]
        files = {name for name, member in members if member.isfile() or member.issym()}
        # first: a file may be a directory now, and a directory a link to another one, not to remove files through
        for name in sorted(previous - files):
            if not any(p.is_symlink() for p in Path(name).parents):
                _remove(Path(name))
        for name, member in members:
            if member.isdir():
                if (path := Path(name)).is_symlink() or (path.exists() and not path.is_dir()):
                    _remove(path)
                path.mkdir(parents=True, exist_ok=True)
            elif member.isfile() or member.issym():
                written += _synced(archive, member, Path(name))
    listing.write_text(json.dumps(sorted(files)))
    sys.stdout.write(f"xcraft sync: {written} files written, {len(previous - files)} removed, of {len(files)}\n")


def main() -> None:
    """Synchronize the directories of the parsed spec on the input with their archive."""
    for line in dict.fromkeys(line for line in sys.stdin.read().splitlines() if line.startswith(MARK)):
        archive, directory = line.removeprefix(MARK).split(" ", 1)
        Path(directory).mkdir(parents=True, exist_ok=True)
        os.chdir(directory)
        _sync(archive)


main()
