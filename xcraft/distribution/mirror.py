"""The copy of the latest snapshots of a stage, for the mirrors to sync from, see docs/publishing-layout-design.md.

The copy has the paths of the storage, `<dir>/<kind>/<release>/<stage>/latest`, each a symlink to a version of its own,
`.latest-<generation>`, or `.latest-<generation>-<n>` when made again, made from the public endpoint of the storage, its
signed manifest checked first, then switched at once: an rsync session sees one complete tree. A file has the date of
the storage, its Last-Modified, and fixed modes, so a copy made again from scratch is the same for rsync, which compares
sizes and dates: the mirrors transfer nothing again. A file of the previous version, of the same path, SHA-256, checked
again, and date, is hard linked rather than downloaded.
"""

from __future__ import annotations

import contextlib
import fcntl
import itertools
import os
import shutil
import time
from typing import TYPE_CHECKING, NoReturn

from xcraft.builds.cache import BuildError
from xcraft.distribution.publish import snapshot_tree
from xcraft.process import sha256_of, thread_pool
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Generator
    from pathlib import Path

    from xcraft.project import Project, Remote
    from xcraft.signing import Signer

KINDS = ("repos", "isos")
"""The latest snapshots of a stage the copy has."""
_VERSION = ".latest-"
"""The prefix of the versions of a latest snapshot, next to its symlink."""
GRACE = 24 * 3600
"""How long the versions of a latest snapshot are kept once switched from, in seconds, for the rsync sessions reading
them."""


def _local(storage: Remote, tree: str, link: Path, trusted: Signer | None) -> tuple[Path, dict[str, str]] | None:
    """Return the version of the copy of `tree`, at `link`, with the SHA-256 of its files, when its manifest is
    signed by a key the storage trusts.
    """
    if not (link.is_symlink() and (link / trees.MANIFEST).exists()):
        return None
    checked = trees.checked_manifest(storage, tree, (link / trees.MANIFEST).read_bytes(), trusted=trusted)
    return (link.resolve(), checked[1]) if checked else None


def _missing(tree: str, f: str) -> NoReturn:
    msg = f"{tree}/{f} is missing in the storage"
    raise BuildError(msg)


def _date(path: Path, date: dt.datetime) -> None:
    """Give `path` the date `date`, and the mode of the copy."""
    path.chmod(0o644)
    os.utime(path, (date.timestamp(), date.timestamp()))


def _fetch(storage: Remote, path: str, dest: Path, digest: str | None, date: dt.datetime) -> None:
    """Download `path` to `dest`, checking its SHA-256 `digest`, if given, with its `date`."""
    if not remote.download(storage, path, dest) or (digest and sha256_of(dest) != digest):
        msg = f"{path} is missing or corrupted in the storage"
        raise BuildError(msg)
    _date(dest, date)


def _copy(storage: Remote, tree: str, link: Path, trusted: Signer | None) -> bool:
    """Make the copy of the latest snapshot `tree` at `link`, and return whether it changed: not without a snapshot.

    It raises when its manifest is not signed by a trusted key, the copy staying as it is, and when a publication
    changed the snapshot meanwhile, its manifest dated otherwise after the copy than before, to the second: the copy is
    not switched to, and the next run makes it again.
    """
    _remove_old(link)
    dated = remote.modified(storage, f"{tree}/{trees.MANIFEST}")
    root, files = trees.read_tree(storage, tree, trusted=trusted)
    if not files:
        if dated:
            msg = f"{tree}/{trees.MANIFEST} isn't signed by a trusted key, so its copy is left as it is"
            raise BuildError(msg)
        return False
    previous = _local(storage, tree, link, trusted)
    if previous and previous[1] == files:  # its manifest checked too
        return False
    # another directory than the one of the same generation, without its manifest, which rsync sessions may read
    name = f"{_VERSION}{trees.generation(tree, files).rsplit('/', 1)[1]}"
    version = next(v for i in itertools.count() if not (v := link.parent / (f"{name}-{i}" if i else name)).exists())
    sources = {f: f"{root}/{f}" for f in files}
    with thread_pool(remote.REQUESTS) as pool:
        dates = dict(zip(sources, pool.map(lambda f: remote.modified(storage, sources[f]), sources), strict=True))
    part = version.with_name(f"{version.name}.part")

    def copy(f: str) -> None:
        date = dates[f] or _missing(tree, f)
        (part / f).parent.mkdir(parents=True, exist_ok=True)
        old = previous[0] / f if previous else None
        same = previous and old and old.exists() and previous[1].get(f) == files[f]
        # hashed too: damaged since, it is downloaded again, rather than in the next copies too
        if same and old and old.stat().st_mtime == date.timestamp() and sha256_of(old) == files[f]:
            os.link(old, part / f)
        else:
            _fetch(storage, sources[f], part / f, files[f], date)

    try:
        with thread_pool(remote.REQUESTS) as pool:
            list(pool.map(copy, files))
        # the manifest checked, not downloaded again: a publication finished meanwhile would give one of other files
        if (text := trees.manifest_bytes(storage, tree)) is None:
            _missing(tree, trees.MANIFEST)
        (part / trees.MANIFEST).write_bytes(text)
        _date(part / trees.MANIFEST, dated or _missing(tree, trees.MANIFEST))
    except BaseException:  # not left on the disk, of the size of the ISOs
        shutil.rmtree(part, ignore_errors=True)
        raise
    if remote.modified(storage, f"{tree}/{trees.MANIFEST}") != dated:
        shutil.rmtree(part)
        msg = f"{tree} was published again while it was copied: run again"
        raise BuildError(msg)
    _switch(link, part, version)
    return True


def _switch(link: Path, part: Path, version: Path) -> None:
    """Make the copy `part` the version `version` of the latest snapshot at `link`, a new directory, switched at once,
    dating the one it was then, see _remove_old().
    """
    for directory in [part, *(p for p in part.rglob("*") if p.is_dir())]:
        directory.chmod(0o755)
    previous = link.resolve() if link.is_symlink() else None
    part.rename(version)
    if previous and previous.exists():  # before the switch: dated from then even when interrupted after it
        os.utime(previous)
    (swap := link.with_name(f"{link.name}.new")).unlink(missing_ok=True)
    swap.symlink_to(version.name)
    swap.replace(link)
    _remove_old(link)


def _remove_old(link: Path) -> None:
    """Remove the versions of the latest snapshot at `link` switched from more than GRACE ago, by the date of their
    directory, set then: an rsync session may read them still, like a long transfer of an ISO; and the staging
    directories of the runs which failed, abandoned: the runs hold the lock, see _locked().
    """
    current = link.resolve() if link.is_symlink() else None
    for old in link.parent.glob(f"{_VERSION}*"):
        if old.name.endswith(".part") or (old != current and time.time() - old.stat().st_mtime > GRACE):
            shutil.rmtree(old)


@contextlib.contextmanager
def _locked(dest: Path) -> Generator[None]:
    """Hold the lock of the copy in `dest`, which the runs writing in it hold, one after the other: an overlapping one
    waits, rather than removing or replacing the files being written.
    """
    fd = os.open(dest, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def mirrored(project: Project, storage: Remote, dest: Path, trusted: Signer | None) -> list[str]:
    """Make the copy of the latest snapshots of the stage of `project` in `dest`, and return those that changed.

    It raises when one cannot be copied, see _copy(), after copying the others. The runs of `dest` are one after
    the other, see _locked().
    """
    changed: list[str] = []
    problems: list[str] = []
    dest.mkdir(parents=True, exist_ok=True)
    with _locked(dest):
        for tree in (snapshot_tree(project, kind, "latest") for kind in KINDS):
            try:
                if _copy(storage, tree, dest / tree, trusted):
                    changed.append(tree)
            except BuildError as e:
                problems.append(str(e))
    if problems:
        raise BuildError("; ".join(problems))
    return changed


def checked(project: Project, storage: Remote, dest: Path, trusted: Signer | None, *, repair: bool = True) -> list[str]:
    """Return the problems of the copy of the latest snapshots of the stage of `project` in `dest`: its manifests
    not signed by a key the storage trusts, its files missing or damaged, downloaded again unless not `repair`, and
    those the manifests do not have, or that it has none of them.
    """
    if not any((dest / snapshot_tree(project, kind, "latest")).is_symlink() for kind in KINDS):
        return [f"no copy of the latest snapshots of the stage in {dest}"]
    with _locked(dest):
        return _checked(project, storage, dest, trusted, repair=repair)


def _checked(project: Project, storage: Remote, dest: Path, trusted: Signer | None, *, repair: bool) -> list[str]:
    """Return the problems of the copy in `dest` of the latest snapshots of the stage of `project`, see checked()."""
    problems: list[str] = []
    for kind in KINDS:
        tree = snapshot_tree(project, kind, "latest")
        if not (link := dest / tree).is_symlink():
            continue
        if not (local := _local(storage, tree, link, trusted)):
            problems.append(f"{tree}/{trees.MANIFEST}: not signed by a trusted key")
            continue
        version, files = local
        for f, digest in sorted(files.items()):
            if (version / f).is_file() and sha256_of(version / f) == digest:
                continue
            problems.append(f"{tree}/{f}: {'damaged' if (version / f).exists() else 'missing'}")
            if not repair:
                continue
            # a file of its own, not of the hard links of the other versions, downloaded out of the copy, like a new one
            part = version.with_name(f"{version.name}.part") / f
            try:
                part.parent.mkdir(parents=True, exist_ok=True)
                _fetch(
                    storage, f"{tree}/{f}", part, digest, remote.modified(storage, f"{tree}/{f}") or _missing(tree, f)
                )
                (version / f).parent.mkdir(parents=True, exist_ok=True)
                part.replace(version / f)
            except BuildError as e:
                problems.append(f"{tree}/{f}: not repaired, {e}: the copy is to make again")
            finally:
                shutil.rmtree(version.with_name(f"{version.name}.part"), ignore_errors=True)
        extra = {p.relative_to(version).as_posix() for p in version.rglob("*") if p.is_file()} - {
            *files,
            trees.MANIFEST,
        }
        problems += [f"{tree}/{f}: not in the manifest" for f in sorted(extra)]
    return problems
