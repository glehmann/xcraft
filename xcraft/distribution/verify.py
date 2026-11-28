"""Checking that the files xcraft stored are intact, see xcraft verify.

In a remote storage, each file is downloaded and compared with the checksum recorded for it: a source archive with
the SHA-256 in its name, the other files with the signed manifest of their tree, like a build or an ISO. That finds
what the storage lost or altered, like a block Garage lost when its disk filled up. The published repositories and
ISOs are trees too, checked on demand: they are mostly copies of the others. In the local caches, the source archives,
the ISOs, by their image.json, and the RPMs of the builds, by their digests.

A broken file of a remote storage is repaired by uploading it again from the local caches, when they have an identical
copy, which also repairs the copies that share its data, like those of the published snapshots; otherwise its tree is
deleted, its manifest first, for the next push to upload it again. In the local caches, it is deleted, to be built or
downloaded again.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from xcraft import process
from xcraft.distribution import prune
from xcraft.process import sha256_of, thread_pool
from xcraft.project import INTERNAL
from xcraft.signing import dev_signer
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable

    from xcraft.project import Project, Remote

SOURCES = f"{INTERNAL}/sources/"
"""The source archives of a storage, as ``<sha256>/<file>``."""

PUBLISHED = ("repos/", "isos/")
"""The published repositories and ISOs of a storage, checked on demand."""

READS = 4
"""The files read back at once: large ones, like the ISOs, whose time is in their transfer."""


class Problem(NamedTuple):
    """What fails the check: a source archive, a tree, a cached ISO or build, with why, and its files that fail."""

    path: str
    why: str
    files: tuple[str, ...] = ()


def _read_back(storage: Remote, path: str) -> tuple[str | None, str]:
    """Return the SHA-256 of `path` in the storage, read back, or None, with why it could not be read."""
    with tempfile.TemporaryDirectory(prefix="xcraft-verify-") as tmp:
        dest = Path(tmp) / "file"
        try:
            if not remote.download(storage, path, dest):
                return None, "missing"
        except (remote.RemoteError, OSError) as e:
            return None, f"unreadable: {e}"
        return sha256_of(dest), ""


def _failing(storage: Remote, expected: dict[str, str], on_line: Callable[[str], None]) -> dict[str, str]:
    """Return those of the paths of `expected` whose contents, read back, are not of their SHA-256, with why."""

    def check(path: str) -> str:
        on_line(path)
        digest, why = _read_back(storage, path)
        return why or ("" if digest == expected[path] else f"not of its SHA-256 {expected[path][:12]}")

    with thread_pool(READS) as pool:
        return {path: why for path, why in zip(expected, pool.map(check, expected), strict=True) if why}


def remote_problems(
    project: Project,
    storage: Remote,
    *,
    published: bool = False,
    under: list[str] | None = None,
    on_line: Callable[[str], None] = lambda _: None,
) -> list[Problem]:
    """Return what is broken in `storage`: its source archives and its trees, the published repositories and ISOs too
    with `published`, or those `under` some paths only; the trees signed by a trusted key of the storage, or by the
    developer's key.
    """
    files: dict[str, remote.Entry] = {}
    for prefix in under or (f"{INTERNAL}/", *(PUBLISHED if published else ())):
        files |= prune.listing(storage, prefix)
    # <sha256>/<file>, but the pages of the directories
    sources = {
        f: digest
        for f in files
        if f.startswith(SOURCES) and len(parts := f.removeprefix(SOURCES).split("/")) == len(("sha256", "file"))
        for digest in parts[:1]
    }
    problems = [Problem(f, why, (f,)) for f, why in _failing(storage, sources, on_line).items()]
    signer = project.signer or dev_signer(project)
    for tree in prune.trees_of(files):
        root, manifest = trees.read_tree(storage, tree, trusted=signer)
        if not manifest:
            why = "manifest not signed by a trusted key" if trees.unverified_manifest(storage, tree) else "unreadable"
            problems.append(Problem(tree, why))
            continue
        expected = {f"{root}/{name}": digest for name, digest in manifest.items()}
        missing = {f: "missing" for f in expected if f not in files}
        failing = missing | _failing(storage, {f: d for f, d in expected.items() if f not in missing}, on_line)
        if failing:
            why = ", ".join(f"{f.removeprefix(f'{root}/')}: {w}" for f, w in sorted(failing.items()))
            problems.append(Problem(tree, why, tuple(sorted(failing))))
    return problems


def cache_problems(project: Project) -> list[Problem]:
    """Return what fails the check in the caches: the source archives, the ISOs and the builds."""
    problems = [
        Problem(str(f), "not of the SHA-256 it is named by", (str(f),))
        for f in sorted(project.source_cache.glob("*/*"))
        if f.is_file() and not f.name.startswith(".") and sha256_of(f) != f.parent.name
    ]
    for image in sorted((project.state / "cache/isos").glob("*/*/image.iso")):
        recorded = image.with_name("image.json")
        if not recorded.exists() or json.loads(recorded.read_text()).get("sha256") != sha256_of(image):
            problems.append(Problem(str(image.parent), "image.iso not of the SHA-256 of its image.json", (str(image),)))
    if shutil.which("rpm"):  # the digests the RPMs have, without their signatures, checked when used
        for build in sorted((project.state / "cache/builds").glob("*/*/*/*/")):
            rpms = sorted(str(p) for p in build.rglob("*.rpm"))
            if rpms and process.run(["rpm", "-K", "--nosignature", *rpms], check=False, capture=True).returncode:
                problems.append(Problem(str(build), "RPMs whose digests do not match", tuple(rpms)))
    return problems


def _cached(project: Project, tree: str, name: str, digest: str) -> Path | None:
    """Return the file of the caches with the contents of the file `name` of the tree `tree` of a storage, or of the
    source archives with no tree, of SHA-256 `digest`, if any: the trees of .xcraft/ are under the same paths in the
    caches, .xcraft/cache/, without their generation.
    """
    if tree == SOURCES:
        found = project.source_cache / name
    else:
        found = project.state / "cache" / tree.removeprefix(f"{INTERNAL}/") / name
    return found if found.is_file() and sha256_of(found) == digest else None


def repair(project: Project, storage: Remote, problems: list[Problem]) -> tuple[list[str], list[str]]:
    """Repair the `problems` of `storage`, see remote_problems(), and return those sent again from the caches, and
    those removed: the trees with a trusted manifest, and the source archives; the others, untrusted or published, are
    left, to remove or publish again.
    """
    sent, removed = [], []
    for problem in problems:
        if problem.path.startswith(PUBLISHED) or not problem.files:
            continue
        if problem.path.startswith(SOURCES):
            tree, root = SOURCES, SOURCES.removesuffix("/")
            manifest = {problem.path.removeprefix(SOURCES): problem.path.removeprefix(SOURCES).split("/")[0]}
        else:
            tree = problem.path
            root, manifest = trees.read_tree(storage, tree, trusted=project.signer or dev_signer(project))
        names = [f.removeprefix(f"{root}/") for f in problem.files]
        cached = {f"{root}/{n}": _cached(project, tree, n, manifest[n]) for n in names if n in manifest}
        if cached and all(cached.values()):
            remote.transfer(storage, {f: path for f, path in cached.items() if path})
            sent.append(problem.path)
        elif problem.path.startswith(SOURCES):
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
