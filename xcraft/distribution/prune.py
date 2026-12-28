"""Keep builds and ISOs in any snapshot or within the grace period for failed publications. Garage shares their
blocks, so pruning published builds would free nothing. Use the recorded inputs if a cumulative manifest is missing.
Never prune during publication: it may need a build being deleted. See docs/publishing-layout-design.md.
"""

from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, NamedTuple

from rich.markup import escape

from xcraft.builds.cache import BUILDS, BuildError
from xcraft.display import warn
from xcraft.distribution.iso import ISOS
from xcraft.distribution.released import INPUTS, SnapshotInputs, inputs_tree
from xcraft.process import sha256_of, thread_pool
from xcraft.storage import pages, remote, trees

if TYPE_CHECKING:
    from xcraft.project import Project, Remote

GRACE = 15
"""The days the builds and the ISOs are kept after their push, published or not."""
UNFINISHED = 1
"""The days after which an unfinished upload is not running anymore, but failed."""
_KINDS = {BUILDS: ("repos", ".rpm"), ISOS: ("isos", ".iso")}
"""The publications of the trees of each prefix, and the files they copy."""


class UnreadableError(BuildError):
    """Raised when the file `path` of a publication can't be read."""

    def __init__(self, path: str, cause: remote.RemoteError | None = None) -> None:
        """Tell that `path` can't be read, for `cause`, if known."""
        super().__init__(
            f"{path} could not be read{f': {str(cause).removesuffix(".")}' if cause else ''}. No files were removed. "
            "The snapshot may still need these builds or ISOs. Check storage availability and permissions, then retry."
        )
        self.path = path


class Pruned(NamedTuple):
    """What pruning removes: the trees of the builds and of the ISOs, and the files, with their total size, and the
    unfinished uploads it cancels.
    """

    trees: list[str]
    files: list[str]
    size: int
    uploads: tuple[remote.Unfinished, ...] = ()


def listing(storage: Remote, prefix: str) -> dict[str, remote.Entry]:
    """Return the files below `prefix`, by path in the storage, with their sizes and dates, but the pages."""
    with remote.s3_client(storage, f"list {prefix}") as s3:
        return {f"{prefix}{f}": entry for f, entry in remote.objects(s3, storage.bucket, prefix, below=True)[1].items()}


def trees_of(files: dict[str, remote.Entry]) -> list[str]:
    """Return the trees of `files`, those with a manifest."""
    return sorted(f.removesuffix(f"/{trees.MANIFEST}") for f in files if f.endswith(f"/{trees.MANIFEST}"))


def _packages(files: dict[str, str], suffix: str) -> set[str]:
    """Return the SHA-256 of the packages, or ISOs, of `files`, by their `suffix`: not of the other files, like the
    public key of a signer, which they all have.
    """
    return {digest for f, digest in files.items() if f.endswith(suffix)}


def _ancestors(path: str) -> list[str]:
    return [str(d) for d in PurePosixPath(path).parents][:-1]


def _manifest(storage: Remote, tree: str) -> tuple[str, dict[str, str]]:
    path = f"{tree}/{trees.MANIFEST}"
    try:
        found = trees.unverified_manifest(storage, tree)
    except remote.RemoteError as e:  # like a damaged file, which the storage sends only a part of
        raise UnreadableError(path, e) from e
    if not found:
        raise UnreadableError(path)
    return found


def _inputs(storage: Remote, tree: str) -> dict[str, str]:
    root, files = _manifest(storage, tree)
    inputs = f"{root}/{INPUTS}"
    with tempfile.TemporaryDirectory(prefix="xcraft-inputs-") as tmp:
        try:
            found = remote.download(storage, inputs, path := Path(tmp) / INPUTS)
        except remote.RemoteError as e:
            raise UnreadableError(inputs, e) from e
        if not found or sha256_of(path) != files.get(INPUTS):
            raise UnreadableError(inputs)
        try:
            return SnapshotInputs.model_validate_json(path.read_bytes()).files
        except ValueError as e:
            raise UnreadableError(inputs) from e


_Likeness = tuple[str, int]


def _likeness(path: str, entry: remote.Entry) -> _Likeness:
    """Return what the file `path` of a build, or of a pushed ISO, and its copy in a snapshot have the same but their
    contents: the name of a package, and the size, as an ISO is renamed when published.
    """
    return PurePosixPath(path).name if path.endswith(".rpm") else "", entry[0]


def _published(storage: Remote, published: str, suffix: str) -> tuple[set[str], set[_Likeness], set[_Likeness]]:
    """Return the SHA-256 of the packages, or ISOs, of the publications below `published`, and of what their latest
    snapshots were made from, or raise when one cannot be read. With the likeness of those of the snapshots without a
    manifest, and of all, for the earlier generations of the trees.
    """
    files = listing(storage, f"{published}/")
    tree_paths = trees_of(files)
    known = set(tree_paths)
    others = {f: e for f, e in files.items() if f.endswith(suffix) and known.isdisjoint(_ancestors(f))}
    for tree in sorted({"/".join(f.split("/")[:4]) for f in others}):  # <kind>/<release>/<stage>/<snapshot>
        warn(f"{escape(tree)} has no manifest, so the builds and ISOs named like its files are kept")
    inputs = trees_of(listing(storage, f"{inputs_tree(published)}/"))
    with thread_pool(remote.REQUESTS) as pool:
        manifests = list(pool.map(lambda tree: _manifest(storage, tree)[1], tree_paths))
        made = list(pool.map(lambda tree: _inputs(storage, tree), inputs))
    return (
        {digest for files in [*manifests, *made] for digest in _packages(files, suffix)},
        {_likeness(f, e) for f, e in others.items()},
        {_likeness(f, e) for f, e in files.items() if f.endswith(suffix)},
    )


def pruned(storage: Remote, keep_days: int, now: dt.datetime) -> Pruned:
    """Return what pruning the storage removes: the builds and ISOs no publication has, pushed more than `keep_days` ago
    and not written since, the files of the older generations of the others, and the uploads unfinished for more than
    UNFINISHED days.

    A build or an ISO whose manifest cannot be read is pruned too: no command uses it. Raise when the publications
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
    """Return what pruning the trees below `prefix` removes, see pruned()."""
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
        # an earlier generation published, which another one replaced since, keeps it, with its packages: by likeness,
        # as no manifest has their SHA-256 anymore
        earlier = {
            f for f in below[tree] if f.endswith(suffix) and f not in current and _likeness(f, files[f]) in alike
        }
        if (
            # pushed, or another generation being pushed, its manifest not written yet
            any(files[f][1] >= since for f in below[tree])
            or published & _packages(names, suffix)
            or any(_likeness(f, files[f]) in like for f in current & files.keys() if f.endswith(suffix))
            or earlier
        ):
            used = current | {f"{tree}/{trees.MANIFEST}"} | earlier
            garbage += [f for f in below[tree] if f not in used and files[f][1] < since]
        else:
            removed.append(tree)
            garbage += below[tree]
    return Pruned(removed, sorted(garbage), sum(files[f][0] for f in garbage))


def prune(project: Project, storage: Remote, pruning: Pruned) -> None:
    """Remove what `pruning` has, and update the pages of the directories."""
    remote.cancel(storage, pruning.uploads)
    trees.delete_files(storage, pruning.files)
    prefixes = tuple(f"{prefix}/" for prefix in _KINDS)
    used = {d for prefix in prefixes for f in listing(storage, prefix) for d in _ancestors(f)}
    emptied = {d for f in pruning.files for d in _ancestors(f) if d.startswith(prefixes) and d not in used}
    remote.delete(storage, [f"{d}/{remote.INDEX}" for d in sorted(emptied)])
    parents = {_ancestors(f)[0] for f in [*pruning.files, *emptied]} - emptied
    pages.update_pages(project, storage, sorted(f"{d}/" for d in parents))
