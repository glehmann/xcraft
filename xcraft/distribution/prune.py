"""Pruning the remote storage: the builds no publication has, see docs/publishing-layout-design.md.

What is published is the reference: the builds whose packages a snapshot of the repositories of a stage has, dated or
latest, are kept, so that any published state is a starting point for a fix, as are those pushed during the grace
period, for a publication failing, its builds waiting for the next one. The latest snapshot of a cumulative stage
without its manifest, while it changes, or after a publication interrupted then, has the packages of what it was made
from. The ISOs pushed, which the snapshots of the ISOs copy, are kept the same way, by those snapshots, dated or latest:
they keep no build of their own, an ISO kept longer than the snapshots of its packages is not a starting point anymore.
The copies of Garage share their blocks: removing
the builds of a snapshot would free nothing. It must not run during a publication, which may copy a build it removes.
"""

from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, NamedTuple, NoReturn

from rich.markup import escape

from xcraft.builds.cache import BUILDS, BuildError
from xcraft.display import warn
from xcraft.distribution import upload
from xcraft.distribution.iso import ISOS
from xcraft.process import sha256_of, thread_pool
from xcraft.storage import pages, remote, trees

if TYPE_CHECKING:
    from xcraft.project import Project, Remote

GRACE = 15
"""The days the builds and the ISOs are kept after their push, published or not."""
UNFINISHED = 1
"""The days after which an unfinished upload is not running anymore, but failed, with its cancellation."""
_KINDS = {BUILDS: ("repos", ".rpm"), ISOS: ("isos", ".iso")}
"""The publications of the trees of each prefix, their snapshots by release and stage, and the files they copy."""


class Pruned(NamedTuple):
    """What pruning removes: the trees of the builds and of the ISOs, and the files of the storage, with their total
    size; and what it cancels, the unfinished uploads, whose size is unknown.
    """

    trees: list[str]
    files: list[str]
    size: int
    uploads: tuple[remote.Unfinished, ...] = ()


def listing(storage: Remote, prefix: str) -> dict[str, remote.Entry]:
    """Return the files below `prefix`, by path in the storage, with their sizes and dates, but the pages."""
    with remote.writing(storage, f"list {prefix}") as s3:
        return {f"{prefix}{f}": entry for f, entry in remote.objects(s3, storage.bucket, prefix, below=True)[1].items()}


def trees_of(files: dict[str, remote.Entry]) -> list[str]:
    """Return the trees of `files`, those with a manifest."""
    return sorted(f.removesuffix(f"/{trees.MANIFEST}") for f in files if f.endswith(f"/{trees.MANIFEST}"))


def _packages(files: dict[str, str], suffix: str) -> set[str]:
    """Return the SHA-256 of the packages, or ISOs, of `files`, by their `suffix`: not of the other files, like the
    public key of a signer, which the builds and the snapshots it signs all have.
    """
    return {digest for f, digest in files.items() if f.endswith(suffix)}


def _ancestors(path: str) -> list[str]:
    """Return the directories `path` is in, the nearest first."""
    return [str(d) for d in PurePosixPath(path).parents][:-1]


def _unreadable(path: str) -> NoReturn:
    msg = f"{path} can't be read, so nothing is removed: it may need any build or ISO"
    raise BuildError(msg)


def _snapshot(storage: Remote, tree: str) -> dict[str, str]:
    """Return the files of the snapshot `tree`, without checking its signature."""
    found = trees.unverified_manifest(storage, tree) or _unreadable(f"{tree}/{trees.MANIFEST}")
    return found[1]


def _inputs(storage: Remote, tree: str) -> dict[str, str]:
    """Return the files of what the latest snapshot of the tree of inputs `tree` was made from, without checking its
    signature.
    """
    root, files = trees.unverified_manifest(storage, tree) or _unreadable(f"{tree}/{trees.MANIFEST}")
    with tempfile.TemporaryDirectory(prefix="xcraft-inputs-") as tmp:
        found = remote.download(storage, f"{root}/{upload.INPUTS}", path := Path(tmp) / upload.INPUTS)
        if not found or sha256_of(path) != files.get(upload.INPUTS):
            _unreadable(f"{root}/{upload.INPUTS}")
        try:
            return upload.SnapshotInputs.model_validate_json(path.read_bytes()).files
        except ValueError:
            _unreadable(f"{root}/{upload.INPUTS}")


_Likeness = tuple[str, int]
"""What tells a file of a snapshot without a manifest, see _likeness()."""


def _likeness(path: str, entry: remote.Entry) -> _Likeness:
    """Return what the file `path` of a build, or of an ISO pushed, and its copy in a snapshot have the same, but their
    contents: the name of a package, and the size, as an ISO is named when it is published.
    """
    return PurePosixPath(path).name if path.endswith(".rpm") else "", entry[0]


def _published(storage: Remote, published: str, suffix: str) -> tuple[set[str], set[_Likeness], set[_Likeness]]:
    """Return the SHA-256 of the packages, or ISOs, by their `suffix`, of the publications of the storage, `published`
    below, and of what their latest snapshots were made from: it raises when one of those listed cannot be read. With
    the likeness of those of the snapshots without a manifest, like those of a publication interrupted, or lost, and
    of all of them, for the earlier generations of the builds and ISOs, whose SHA-256 no manifest has anymore.
    """
    files = listing(storage, f"{published}/")
    tree_paths = trees_of(files)
    known = set(tree_paths)
    others = {f: e for f, e in files.items() if f.endswith(suffix) and known.isdisjoint(_ancestors(f))}
    for tree in sorted({"/".join(f.split("/")[:4]) for f in others}):  # <kind>/<release>/<stage>/<snapshot>
        warn(f"{escape(tree)} has no manifest, so the builds and ISOs named like its files are kept")
    inputs = trees_of(listing(storage, f"{upload.inputs_tree(published)}/"))
    with thread_pool(remote.REQUESTS) as pool:
        manifests = list(pool.map(lambda tree: _snapshot(storage, tree), tree_paths))
        made = list(pool.map(lambda tree: _inputs(storage, tree), inputs))
    return (
        {digest for files in [*manifests, *made] for digest in _packages(files, suffix)},
        {_likeness(f, e) for f, e in others.items()},
        {_likeness(f, e) for f, e in files.items() if f.endswith(suffix)},
    )


def pruned(storage: Remote, keep_days: int, now: dt.datetime) -> Pruned:
    """Return what pruning the storage removes: the builds whose packages, of any of their generations, no publication
    has, and the ISOs no snapshot of the ISOs has, pushed more than `keep_days` ago, none of their files written since,
    and the files of the generations of the others their manifests do not have anymore, but those published, or of no
    tree, written more than `keep_days` ago; and the uploads unfinished since more than UNFINISHED days, to any path.

    A build or an ISO whose manifest cannot be read is pruned too: no command uses it. It raises when the publications
    cannot all be read.
    """
    since = now - dt.timedelta(days=keep_days)
    found = [_pruned(storage, prefix, *kind, since) for prefix, kind in _KINDS.items()]
    return Pruned(
        [t for f in found for t in f.trees],
        [x for f in found for x in f.files],
        sum(f.size for f in found),
        tuple(remote.unfinished_uploads(storage, now - dt.timedelta(days=UNFINISHED))),
    )


def _pruned(storage: Remote, prefix: str, published_in: str, suffix: str, since: dt.datetime) -> Pruned:
    """Return what pruning the trees below `prefix` removes, those whose files of `suffix` no publication of
    `published_in` has, and the garbage, older than `since`, see pruned().
    """
    files, (published, like, alike) = listing(storage, f"{prefix}/"), _published(storage, published_in, suffix)
    tree_paths = trees_of(files)
    with thread_pool(remote.REQUESTS) as pool:
        manifests = dict(
            zip(tree_paths, pool.map(lambda tree: trees.unverified_manifest(storage, tree), tree_paths), strict=True)
        )
    below: dict[str | None, list[str]] = {}
    for f in files:
        below.setdefault(next((d for d in _ancestors(f) if d in manifests), None), []).append(f)
    removed, garbage = [], [f for f in below.get(None, []) if files[f][1] < since]
    for tree, found in manifests.items():
        root, names = found or (tree, {})
        current = {f"{root}/{f}" for f in names}
        copied = {f for f in current & files.keys() if f.endswith(suffix)}
        # an earlier generation published, which another one replaced since, keeps it, with its packages: by likeness,
        # as no manifest has their SHA-256 anymore
        earlier = {
            f for f in below[tree] if f.endswith(suffix) and f not in current and _likeness(f, files[f]) in alike
        }
        if (
            files[f"{tree}/{trees.MANIFEST}"][1] >= since
            or (found and published & _packages(found[1], suffix))
            or any(_likeness(f, files[f]) in like for f in copied)
            or earlier
            # another generation being pushed, its manifest not written yet
            or any(files[f][1] >= since for f in below[tree])
        ):
            used = current | {f"{tree}/{trees.MANIFEST}"} | earlier
            garbage += [f for f in below[tree] if f not in used and files[f][1] < since]
        else:
            removed.append(tree)
            garbage += below[tree]
    return Pruned(removed, sorted(garbage), sum(files[f][0] for f in garbage))


def prune(project: Project, storage: Remote, pruning: Pruned) -> None:
    """Remove from the storage what `pruning` has, the manifests first: an interrupted pruning must not leave a tree
    trusted without all its files; with the pages of the directories emptied, and those of their parents updated.
    """
    remote.cancel(storage, pruning.uploads)
    manifests = [f for f in pruning.files if f.endswith(f"/{trees.MANIFEST}")]
    remote.delete(storage, manifests)
    remote.delete(storage, [f for f in pruning.files if f not in manifests])
    prefixes = tuple(f"{prefix}/" for prefix in _KINDS)
    used = {d for prefix in prefixes for f in listing(storage, prefix) for d in _ancestors(f)}
    emptied = {d for f in pruning.files for d in _ancestors(f) if d.startswith(prefixes) and d not in used}
    remote.delete(storage, [f"{d}/{remote.INDEX}" for d in sorted(emptied)])
    parents = {_ancestors(f)[0] for f in [*pruning.files, *emptied]} - emptied
    pages.update_pages(project, storage, sorted(f"{d}/" for d in parents))
