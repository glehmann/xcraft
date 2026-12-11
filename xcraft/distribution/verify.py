"""Checking that the files xcraft stored are intact, see xcraft verify.

In a remote storage, each file is downloaded and compared with the checksum recorded for it: a source archive, or a
blob of the copy of the base images, with the SHA-256 in its name, the copies of the upstream packages with their
metadata, the other files with the signed manifest of their tree, like a build or an ISO. That finds what the storage
lost or altered, like a block Garage lost when its disk filled up. The published repositories and ISOs are trees too,
checked on demand: they are mostly copies of the others. In the local caches, the source archives, the ISOs, by their
image.json, and the builds, by their signed manifests, and their RPMs by their digests.

A broken file of a remote storage is repaired by uploading it again from the local caches, when they have an identical
copy, which also repairs the copies that share its data, like those of the published snapshots; otherwise its tree is
deleted, its manifest first, for the next push to upload it again, once a file of it is confirmed lost through S3: not
for a read which failed, like when the network does, or a node of the storage, unless asked to. In the local caches, it
is deleted, to be built or downloaded again.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import re
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from rich.markup import escape

from xcraft import process
from xcraft.buildenv import image_copy, repodata, upstream_copy
from xcraft.builds import ccache
from xcraft.builds.cache import BUILDS, BuildError, build_packages
from xcraft.display import warn
from xcraft.distribution import prune, upload, upstream_signed
from xcraft.distribution.iso import ISOS, Image
from xcraft.process import sha256_of, thread_pool
from xcraft.project import INTERNAL
from xcraft.signing import dev_signer
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from xcraft.display import Transfer
    from xcraft.project import Project, Remote

SOURCES = f"{INTERNAL}/sources/"
"""The source archives of a storage, as ``<sha256>/<file>``."""

_NAMED = (SOURCES, f"{image_copy.PREFIX}/")
"""The files named after their SHA-256, their own trees: the source archives, and the blobs of the copy of the base
images, which the next push uploads again once deleted."""

PUBLISHED = ("repos/", "isos/")
"""The published repositories and ISOs of a storage, checked on demand."""

_DEPTHS = {f"{BUILDS}/": 6, f"{ISOS}/": 4, **dict.fromkeys(PUBLISHED, 4)}
"""The components of the paths of the trees of each prefix, see build_path(), iso_path() and snapshot_tree()."""

_COPIES = {f"{upstream_copy.PREFIX}/": 1, f"{upstream_signed.PREFIX}/": 2}
"""The components of the directories of the copies of the upstream packages under each prefix: ``<arch>``, or
``<key>/<arch>`` for those signed.
"""

READS = 4
"""The files read back at once: large ones, like the ISOs, whose time is in their transfer."""


class Problem(NamedTuple):
    """What fails the check: a source archive, a tree, a cached ISO or build, with why, and its files that fail."""

    path: str
    why: str
    files: tuple[str, ...] = ()


def _read_back(storage: Remote, path: str, read: Callable[[int], None]) -> tuple[str | None, str]:
    """Return the SHA-256 of `path` in the storage, read back, or None, with why it could not be read, giving `read`
    the bytes read as they come.
    """
    seen = 0

    def report(blocks: int, block: int, total: int) -> None:  # the urlretrieve hook of the downloads
        nonlocal seen
        now = min(blocks * block, total) if total > 0 else blocks * block
        read(now - seen)
        seen = now

    with tempfile.TemporaryDirectory(prefix="xcraft-verify-") as tmp:
        dest = Path(tmp) / "file"
        try:
            if not remote.download(storage, path, dest, report=report):
                return None, "missing"
        except (remote.RemoteError, OSError) as e:
            return None, f"unreadable: {e}"
        return sha256_of(dest), ""


class Plan(NamedTuple):
    """What to read back of a storage, see plan(): each file expected, with the tree it is in, the directory of its
    files, and its SHA-256, those its tree has but the storage not, and the trees whose manifests fail already.
    """

    expected: dict[str, tuple[str, str, str]]
    sizes: dict[str, int]
    missing: dict[str, tuple[str, str]]
    problems: list[Problem]

    @property
    def size(self) -> int:
        """Return the bytes to read back."""
        return sum(self.sizes.values())


def _copies(files: dict[str, remote.Entry]) -> list[str]:
    """Return the copies of the upstream packages of `files`, which have metadata rather than a manifest: the
    directories of their files, with their metadata or without, lost.
    """
    found = set()
    for f in files:
        prefix = next((p for p in _COPIES if f.startswith(p)), "")
        if prefix and len(parts := f.removeprefix(prefix).split("/")) > _COPIES[prefix]:
            found.add(prefix + "/".join(parts[: _COPIES[prefix]]))
    return sorted(found)


def _without_manifest(files: dict[str, remote.Entry], under: list[str], since: dt.datetime) -> list[str]:
    """Return the builds, ISOs and snapshots of `files` without a manifest, which the storage lost, or their upload,
    interrupted, did not write: of those whole in the directories `under`, last written before `since`.
    """
    written: dict[str, dt.datetime] = {}
    for f, (_, date) in files.items():
        depth = next((d for prefix, d in _DEPTHS.items() if f.startswith(prefix)), None)
        if depth and len(parts := f.split("/")) > depth:
            tree = "/".join(parts[:depth])
            written[tree] = max(date, written.get(tree, date))
    return sorted(
        tree
        for tree, date in written.items()
        if date < since
        and f"{tree}/{trees.MANIFEST}" not in files
        and any(f"{tree}/".startswith(f"{path.rstrip('/')}/") for path in under)
    )


def _entries(project: Project, storage: Remote, directory: str) -> dict[str, str]:
    """Return the packages of the copy `directory`, by SHA-256, with their paths in it, as its metadata says: that they
    are as copied, which nothing signs, but for the copies signed again, whose metadata are signed by the key they are
    under, which must be a trusted key of the storage, or the developer's.
    """
    prefix, name = directory.rsplit("/", 1)
    signer = None
    if prefix.startswith(f"{upstream_signed.PREFIX}/"):
        fingerprint, own = prefix.rsplit("/", 1)[1], project.signer or dev_signer(project)
        if own and own.key == fingerprint:
            signer = (fingerprint, own.public_key())
        elif fingerprint in storage.trusted_keys and (key := trees.public_key(storage, fingerprint)):
            signer = (fingerprint, key)
        else:
            msg = f"{directory}: its metadata are not signed by a trusted key"
            raise upstream_copy.UpstreamError(msg)
    with tempfile.TemporaryDirectory(prefix="xcraft-copy-") as tmp:
        entries = upstream_copy.read(storage, name, Path(tmp), prefix, signer)[0]
    return {digest: repodata.location(entry) for digest, entry in entries.items()}


def plan(
    project: Project,
    storage: Remote,
    *,
    published: bool = False,
    under: list[str] | None = None,
    now: dt.datetime | None = None,
    on_line: Callable[[str], None] = lambda _: None,
) -> Plan:
    """Return what to read back of `storage`, see Plan: its source archives and its trees, the published repositories
    and ISOs too with `published`, or those `under` some paths only, whose manifests are read, each given to `on_line`;
    the trees signed by a trusted key of the storage, see remote.trusting(), or by the developer's key, and the copies
    of the upstream packages. Those without a manifest, or copies without repomd.xml, are problems, see
    _without_manifest(), but those written less than a day before `now`, by an upload which may be running. Raise when
    there is nothing to check under one of them, like inside a tree, without its manifest.
    """
    files: dict[str, remote.Entry] = {}
    prefixes = under or [f"{INTERNAL}/", *(PUBLISHED if published else ())]
    for prefix in prefixes:
        found = prune.listing(storage, f"{prefix.rstrip('/')}/")
        files |= found or {f: e for f, e in prune.listing(storage, prefix).items() if f == prefix}  # of one file
    # the source archives, which are their own trees: <sha256>/<file>, but the pages of the directories
    expected = {
        f: (f, f, digest)
        for f in files
        if f.startswith(SOURCES) and len(parts := f.removeprefix(SOURCES).split("/")) == len(("sha256", "file"))
        for digest in parts[:1]
    }
    # and so the blobs of the copy of the base images, named after their SHA-256
    expected |= {
        f: (f, f, name)
        for f in files
        if f.startswith(f"{image_copy.PREFIX}/") and re.fullmatch("[0-9a-f]{64}", name := f.rsplit("/", 1)[1])
    }
    since = (now or dt.datetime.now(dt.UTC)) - dt.timedelta(days=prune.UNFINISHED)
    problems = [
        Problem(tree, "it has no manifest: it was lost, or its upload didn't finish")
        for tree in _without_manifest(files, prefixes, since)
    ]
    missing = {}
    signer = project.signer or dev_signer(project)
    for tree in prune.trees_of(files):
        on_line(tree)
        root, manifest = trees.read_tree(storage, tree, trusted=signer)
        if not manifest:
            why = "manifest not signed by a trusted key" if trees.unverified_manifest(storage, tree) else "unreadable"
            problems.append(Problem(tree, why))
            continue
        listed = {f"{root}/{name}": digest for name, digest in manifest.items()}
        expected |= {f: (tree, root, digest) for f, digest in listed.items() if f in files}
        missing |= {f: (tree, root) for f in listed if f not in files}
    for directory in _copies(files):
        on_line(directory)
        if f"{directory}/repodata/repomd.xml" not in files:
            if max(e[1] for f, e in files.items() if f.startswith(f"{directory}/")) < since:
                problems.append(Problem(directory, "repodata/repomd.xml is lost, so its packages can't be checked"))
            continue
        try:
            copied = {f"{directory}/{name}": digest for digest, name in _entries(project, storage, directory).items()}
        except (upstream_copy.UpstreamError, remote.RemoteError) as e:
            problems.append(Problem(directory, str(e)))
            continue
        expected |= {f: (directory, directory, digest) for f, digest in copied.items() if f in files}
        missing |= {f: (directory, directory) for f in copied if f not in files}
    for path in under or []:
        if not any(
            f"{f}/".startswith(f"{path.rstrip('/')}/") for f in (*expected, *missing, *(p.path for p in problems))
        ):
            msg = f"nothing to check under {path}: give a source archive, the directory of a tree, or one above"
            raise RuntimeError(msg)
    return Plan(expected, {f: files[f][0] for f in expected}, missing, problems)


@contextlib.contextmanager
def _unshown(_path: str, _size: int) -> Generator[Callable[[int], None]]:
    yield lambda _: None


def remote_problems(storage: Remote, planned: Plan, shown: Transfer = _unshown) -> list[Problem]:
    """Return what is broken in `storage`, of what was `planned`: its files downloaded, READS at once, each `shown`
    while it is, see display.transfers().
    """

    def check(path: str) -> str:
        with shown(path, planned.sizes[path]) as read:
            digest, why = _read_back(storage, path, read)
        expected = planned.expected[path][2]
        return why or ("" if digest == expected else f"not of its SHA-256 {expected[:12]}")

    with thread_pool(READS) as pool:
        failing = {p: why for p, why in zip(planned.expected, pool.map(check, planned.expected), strict=True) if why}
    by_tree: dict[str, tuple[str, dict[str, str]]] = {}
    for path, (tree, root) in planned.missing.items():
        by_tree.setdefault(tree, (root, {}))[1][path] = "missing"
    for path, why in failing.items():
        tree, root, _ = planned.expected[path]
        by_tree.setdefault(tree, (root, {}))[1][path] = why
    problems = list(planned.problems)
    for tree, (root, broken) in sorted(by_tree.items()):
        if tree.startswith(SOURCES):  # a source archive, its own tree
            problems.append(Problem(tree, broken[tree], (tree,)))
        else:
            why = ", ".join(f"{f.removeprefix(f'{root}/')}: {w}" for f, w in sorted(broken.items()))
            problems.append(Problem(tree, why, tuple(sorted(broken))))
    return problems


def cache_problems(project: Project) -> list[Problem]:
    """Return what fails the check in the caches: the source archives, the ISOs and the builds."""
    problems = [
        Problem(str(f), "not of the SHA-256 it is named by", (str(f),))
        for f in sorted(project.source_cache.glob("*/*"))
        if f.is_file() and not f.name.startswith(".") and sha256_of(f) != f.parent.name
    ]
    for tree in sorted(t for t in (project.state / "cache/isos").glob("*/*") if t.is_dir()):
        if not (image := tree / "image.iso").is_file():
            problems.append(Problem(str(tree), "no image.iso", (str(tree),)))
            continue
        try:
            recorded = Image.model_validate_json(image.with_name("image.json").read_bytes()).sha256
        except (FileNotFoundError, ValueError):  # none, or not one
            recorded = ""
        if recorded != sha256_of(image):
            problems.append(Problem(str(image.parent), "image.iso not of the SHA-256 of its image.json", (str(image),)))
    for build in sorted((project.state / "cache/builds").glob("*/*/*/*/")):
        try:
            build_packages(build)
        except BuildError as e:
            problems.append(Problem(str(build), str(e), (str(build),)))
            continue
        # the digests the RPMs have, without their signatures, checked when used
        rpms = sorted(str(p) for p in build.rglob("*.rpm"))
        checked = rpms and shutil.which("rpm")
        if checked and process.run(["rpm", "-K", "--nosignature", *rpms], check=False, capture=True).returncode:
            problems.append(Problem(str(build), "RPMs whose digests do not match", tuple(rpms)))
    return problems


def _cached(project: Project, tree: str, name: str, digest: str) -> Path | None:
    """Return the file of the caches with the contents of the file `name` of the tree `tree` of a storage, or of the
    source archives with no tree, of SHA-256 `digest`, if any: the trees of .xcraft/ are under the same paths in the
    caches, .xcraft/cache/, without their generation, but the compiler caches.
    """
    if tree == SOURCES:
        found = project.source_cache / name
    elif tree.startswith(f"{remote.CCACHE}/"):
        found = ccache.local_path(project, tree.rsplit("/", 1)[1]) / name
    else:
        found = project.state / "cache" / tree.removeprefix(f"{INTERNAL}/") / name
    return found if found.is_file() and sha256_of(found) == digest else None


def _lost(storage: Remote, path: str, digest: str, *, unreadable: bool) -> bool:
    """Return whether the storage lost `path`, of SHA-256 `digest`, for sure, or fails to give it with `unreadable`, see
    remote.lost().
    """
    try:
        return remote.lost(storage, path, digest, unreadable=unreadable)
    except remote.RemoteError as e:
        warn(f"the storage can't tell whether {escape(path)} is lost, so it isn't reported as lost: {escape(str(e))}")
        return False


def _cumulative(project: Project, storage: Remote, latest: str, files: dict[str, str]) -> bool:
    """Return whether the latest snapshot `latest`, of `files`, is of a cumulative stage, as the signed inputs of its
    publication say, whatever the checkout configures: or when they are missing, untrusted, or of other files, like
    those of a previous publication, the next one interrupted before writing them, not to delete its metadata.
    """
    with project.tmp_dir("snapshot-inputs") as work:
        try:
            trusted = project.signer or dev_signer(project)
            if not trees.download_tree(storage, upload.inputs_tree(latest), work, trusted=trusted):
                return True
            inputs = upload.SnapshotInputs.model_validate_json((work / upload.INPUTS).read_bytes())
        except (OSError, ValueError, remote.RemoteError):
            return True
    return inputs.files != files or bool(inputs.snapshot)


def _deletable(project: Project, storage: Remote, path: str, manifest: bytes | None) -> dict[str, str]:
    """Return the SHA-256 of the files of the latest snapshot, or the copy of upstream packages, `path` that a repair
    deletes when the storage lost them, by path in the storage, as its signed `manifest`, read again rather than
    cached, or its metadata, says: none without, while a publication writes it, nor the metadata of the latest snapshot
    of a cumulative stage, the only ones of its older versions, which the next publication reads, to restore rather
    than delete.
    """
    if path.startswith(PUBLISHED):
        trusted = project.signer or dev_signer(project)
        if not manifest or not (checked := trees.checked_manifest(storage, path, manifest, trusted=trusted)):
            return {}
        root, files = checked
        cumulative = path.startswith("repos/") and _cumulative(project, storage, path, files)
        return {f"{root}/{n}": d for n, d in files.items() if not (cumulative and "/repodata/" in f"/{n}")}
    return {f"{path}/{name}": digest for digest, name in _entries(project, storage, path).items()}


def _delete_lost(project: Project, storage: Remote, problem: Problem, *, unreadable: bool) -> bool:
    """Delete the files of `problem`, of a latest snapshot or a copy of upstream packages, the storage lost, see
    _deletable(), and return whether they all are: none a publication wrote while they were checked, which deletes the
    manifest of the latest snapshot before writing them, read again after them. One may still write them between that
    read and the deletion: Garage has no conditional deletes, and no publication must run meanwhile, see
    docs/publishing.md.
    """
    manifest = f"{problem.path}/{trees.MANIFEST}"
    text = remote.contents(storage, manifest) if problem.path.startswith(PUBLISHED) else None
    digests = _deletable(project, storage, problem.path, text)
    lost = [f for f in problem.files if f in digests and _lost(storage, f, digests[f], unreadable=unreadable)]
    if text is not None and remote.contents(storage, manifest) != text:
        return False
    remote.delete(storage, lost)
    return len(lost) == len(problem.files)


def repair(
    project: Project, storage: Remote, problems: list[Problem], *, unreadable: bool = False
) -> tuple[list[str], list[str]]:
    """Repair the `problems` of `storage`, see remote_problems(), and return those sent again from the caches, and those
    removed, the storage having lost them, see remote.lost(): the trees with a trusted manifest, the source archives and
    the blobs of the copy of the base images; the others, untrusted or published, are left, to remove or publish again,
    and so are those which only could not be read, but with `unreadable` those the storage fails to give while it
    answers about them. Of a compiler cache, of a copy of the upstream packages, or of a latest snapshot, only the files
    lost are, for the next push, or publication, to upload them again, rather than copy those of the storage: not of a
    dated snapshot, which nothing writes again.
    """
    sent: list[str] = []
    removed: list[str] = []
    for problem in problems:
        if not problem.files or (problem.path.startswith(PUBLISHED) and not problem.path.endswith("/latest")):
            continue
        if problem.path.startswith((*_COPIES, *PUBLISHED)):
            if _delete_lost(project, storage, problem, unreadable=unreadable):
                removed.append(problem.path)
            continue
        if problem.path.startswith(_NAMED):
            tree = next(p for p in _NAMED if problem.path.startswith(p))
            root, name = tree.removesuffix("/"), problem.path.removeprefix(tree)
            manifest = {name: name.split("/")[0]}
        else:
            tree = problem.path
            root, manifest = trees.read_tree(storage, tree, trusted=project.signer or dev_signer(project))
        names = [f.removeprefix(f"{root}/") for f in problem.files]
        cached = {f"{root}/{n}": _cached(project, tree, n, manifest[n]) for n in names if n in manifest}
        here = {f: path for f, path in cached.items() if path}
        if cached and all(cached.values()):
            remote.transfer(storage, here)
            sent.append(problem.path)
        elif tree.startswith(f"{remote.CCACHE}/"):
            # not its other entries, which no other machine may have: the next push repairs it
            remote.transfer(storage, here)
            lost = [n for n in names if f"{root}/{n}" not in here and n in manifest]
            remote.delete(
                storage,
                [f for n in lost if _lost(storage, f := f"{root}/{n}", manifest[n], unreadable=unreadable)],
            )
        elif not any(_lost(storage, f"{root}/{n}", manifest[n], unreadable=unreadable) for n in names if n in manifest):
            continue
        elif problem.path.startswith(_NAMED):
            remote.delete(storage, [problem.path])
            removed.append(problem.path)
        else:
            files = prune.listing(storage, f"{problem.path}/")
            prune.prune(
                project, storage, prune.Pruned([problem.path], sorted(files), sum(e[0] for e in files.values()))
            )
            removed.append(problem.path)
    return sent, removed


def repair_caches(problems: list[Problem]) -> list[str]:
    """Remove the cached files or directories of the `problems`, see cache_problems(), and return them."""
    for problem in problems:
        path = Path(problem.path)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):  # its directory, named by its SHA-256, emptied
                path.parent.rmdir()
    return [p.path for p in problems]
