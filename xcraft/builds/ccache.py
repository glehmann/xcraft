"""Share CI's compiler caches per package, release and preview as signed trees, one object per entry.
Fetch missing caches before building because builds run offline. See docs/ccache-sync-design.md.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

from rich.markup import escape

from xcraft import branches
from xcraft.buildenv import container, pinned
from xcraft.buildenv.container import DNF_LOCK
from xcraft.buildenv.lock import cached_lock
from xcraft.display import activity, warn
from xcraft.process import sha256_of
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project, Remote
    from xcraft.signing import Signer


INSTALL = f"{DNF_LOCK} dnf -q -y --disablerepo='*' --enablerepo={pinned.REPO_ID} install ccache"
"""Installs the pinned ccache in a container of the build environment, whose image does not have it."""
LEVEL = 9
"""The zstd level of the shared entries: higher than ccache's, which favors the speed of the builds, for smaller
transfers. For the kernel, on 8 CPUs, from 2,046 MiB at level 1: 1,731 MiB in 20s at level 9, 1,720 MiB in 36s at 12,
1,702 MiB in 77s at 15, and 1,538 MiB in 224s at 19."""
LAST_BUILD = "xcraft-last-build"
"""When the last successful build of the package started: the entries ccache dates after, of their last use, are those
it used or made, and when xcraft clean takes it as used."""
_LOCAL = {"ccache.conf", "tmp", LAST_BUILD}
"""What is not shared: the configuration of a cache, its temporary files, and when its last build started."""


def local_path(project: Project, name: str) -> Path:
    """Return the compiler cache of `name`."""
    return project.state / "ccache" / name


def remote_path(project: Project, name: str, *, released: bool = False) -> str:
    """Return the tree of the compiler cache of `name` in the remote storage, for the release of the checkout, and its
    preview, unless `released`: a push of a preview would replace the entries of master's, which its next build would
    miss, and the other way round. Raise without a release.
    """
    if not (release := project.config.publish.release):
        msg = (
            "the project has no release, so the compiler caches of the remote storage, stored by release, can't be "
            "found: see [publish] in xcraft.toml"
        )
        raise RuntimeError(msg)
    preview = None if released else branches.preview(project)
    return f"{remote.CCACHE}/{release}/{f'{preview}/' if preview else ''}{project.arch}/{name}"


def used(project: Project, name: str) -> bool:
    """Return whether the build root of `name` has ccache."""
    return "ccache" in cached_lock(project).roots.of(project.arch).get(name, [])


def note_build(project: Project, name: str, start: float) -> None:
    """Note that the build of `name` started at `start` succeeded, when it used ccache, see push()."""
    if used(project, name):
        (local_path(project, name) / LAST_BUILD).write_text(f"{start}\n")


def _result(entry: str) -> bool:
    """Return whether `entry` is a result, named by the hash of its inputs, whatever its bytes, unlike a manifest, which
    ccache changes in place.
    """
    return entry.endswith("R")


def _level(path: Path) -> int:
    """Return the zstd level of the entry at `path`, in the header ccache writes."""
    with path.open("rb") as f:
        return f.read(6)[5]


def entries_dated(cache: Path) -> dict[Path, float]:
    """Return the entries of the compiler cache `cache`, but not ccache's other files, with the dates of their last
    use, which ccache gives them.
    """
    return {
        path: path.stat().st_mtime
        for path in cache.rglob("*")
        if path.is_file() and path.relative_to(cache).parts[0] not in _LOCAL and path.name != "stats"
    }


def push(project: Project, storage: Remote, name: str, *, signer: Signer | None) -> bool:
    """Update the compiler cache of `name` in the storage with the local one, and return whether there is one.

    Only the entries its last successful build used or made are kept: not those of older builds, nor the statistics. The
    local cache is compressed again first at `LEVEL`, in place, once: ccache keeps the dates of the entries. Then the
    entries the storage does not have so are uploaded, but the results, the same by name. The others, and those of
    interrupted pushes, are deleted after the new manifest.
    """
    if not (cache := local_path(project, name)).is_dir():
        return False
    signer = trees.required_signer(signer)  # before uploading anything
    since = int(float(last.read_text())) if (last := cache / LAST_BUILD).exists() else 0
    prefix = remote_path(project, name)
    there = set(remote.listing(storage, f"{prefix}/"))  # not those it lost
    stored = {f: d for f, d in trees.read_manifest(storage, prefix, trusted=signer).items() if f in there}
    with project.exclusive():  # the builds use the cache, which this changes
        used = sorted(
            path.relative_to(cache).as_posix() for path, date in entries_dated(cache).items() if date >= since
        )
        if any(_level(cache / entry) != LEVEL for entry in used if entry.endswith(("R", "M"))):
            container.run(
                project.on_host(),  # natively: the compression does not depend on the architecture
                "ccache",
                f"{INSTALL} && CCACHE_DIR=/ccache ccache --recompress {LEVEL}",
                volumes=[f"{cache}:/ccache"],
                show=f"compressing the ccache of {name}",
                install=True,
            )
        manifest = {
            entry: stored[entry] if _result(entry) and entry in stored else sha256_of(cache / entry) for entry in used
        }
        new = [entry for entry in used if manifest[entry] != stored.get(entry)]
        with activity(f"uploading the ccache of {name}") as on_line:
            remote.transfer(
                storage, {f"{prefix}/{entry}": cache / entry for entry in new}, on_line, requests=remote.MANY
            )
            if manifest != stored:
                sizes = {entry: (cache / entry).stat().st_size for entry in manifest}
                trees.write_manifest(storage, prefix, manifest, signer=signer, sizes=sizes)
            stale = [f for f in remote.listing(storage, f"{prefix}/") if f not in manifest and f != trees.MANIFEST]
            remote.delete(storage, [f"{prefix}/{f}" for f in stale])
    return True


def fetch(project: Project, name: str) -> bool:
    """Add the entries of the storage to the local compiler cache of `name`, telling how many could not be downloaded,
    and return whether the storage has one. On a preview, master's cache is fetched first, for the code master changed
    since the last build of the preview, then the preview's, whose ccache manifests replace master's.
    """
    cache = local_path(project, name)

    def wanted(entry: str, digest: str) -> bool:
        # the entries are in the directories of the cache: not the archive of an older xcraft, at the top
        return "/" in entry and (
            not (cache / entry).exists() or (not _result(entry) and sha256_of(cache / entry) != digest)
        )

    start = time.time()
    paths = dict.fromkeys([remote_path(project, name, released=True), remote_path(project, name)])
    with activity(f"downloading the ccache of {name}") as on_line:
        found = [trees.update_tree(project, tree, cache, wanted, on_line) for tree in paths]
    skipped = None if all(s is None for s in found) else sum(s or 0 for s in found)
    if skipped:
        warn(f"{skipped} entries of the ccache of {name} could not be downloaded")
    # dated before the last build, which did not use them, to push those it used only
    if (last := cache / LAST_BUILD).exists():
        before = float(last.read_text()) - 1
        for path in cache.rglob("*"):
            if path.is_file() and path.stat().st_mtime >= start:
                os.utime(path, (before, before))
    return skipped is not None


def fetch_missing(project: Project, name: str) -> None:
    """Fetch the compiler cache of `name` when its builds use one, it has none, and the storage has one."""
    if (
        not project.config.remote
        or not project.config.publish.release
        or local_path(project, name).exists()
        or not used(project, name)
    ):
        return
    try:
        fetch(project, name)
    except (remote.RemoteError, OSError) as e:
        warn(
            "the compiler cache can't be fetched from the remote storage, so the build starts without it: "
            f"{escape(str(e))}"
        )
