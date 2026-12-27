"""Cleaning: removing what xcraft can make or fetch again, unless it was used recently. The removals are lists of paths,
by what they are, like "outdated builds", the same for a dry run.
"""

from __future__ import annotations

import math
import re
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, TypeAdapter

from xcraft import process
from xcraft.buildenv import pinned
from xcraft.buildenv.container import BUILD_IMAGE, IMAGE_LABEL, IMAGE_USE, SIDE_IMAGES, side_name
from xcraft.buildenv.localrepo import OUTPUT_MARKER
from xcraft.buildenv.resolution import resolutions_read
from xcraft.builds import ccache
from xcraft.packaging.sources import read_manifest, refetchable_sources
from xcraft.packaging.specs import specs_read
from xcraft.process import freed
from xcraft.project import LAST_USE

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project


@dataclass(frozen=True)
class Retention:
    """What xcraft clean keeps: what xcraft used since `since`, nothing by its age with math.inf. With `record`, the
    uses without a date are dated now, see unused().
    """

    since: float = math.inf
    record: bool = False

    def unused(self, marker: Path, *others: Path) -> bool:
        """Return whether the last use of something, the mtime of its `marker` or of the `others` dating it too, is
        before `since`. Without any, like for what an xcraft of before made, it counts as used now: with `record`, its
        marker is dated now, which the next cleanups tell its age from.
        """
        if self.since == math.inf:
            return True
        if dates := [p.stat().st_mtime for p in (marker, *others) if p.exists()]:
            return max(dates) < self.since
        if self.record:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        return False


ANY_AGE = Retention()
"""The retention keeping nothing by its age."""


def repos_disk_usage(project: Project) -> int:
    """Return the disk usage of the files only the repositories of xcraft repo, repo*/, have."""
    return freed([r for r in project.root.glob("repo*/") if (r / OUTPUT_MARKER).exists()])


def _existing(removal: dict[str, list[Path]]) -> dict[str, list[Path]]:
    return {what: found for what, paths in removal.items() if (found := [p for p in paths if p.exists()])}


def _build_trees(project: Project) -> list[Path]:
    return sorted((project.state / "cache/builds").glob(f"*/{project.arch}"))


def _newest(path: Path) -> float:
    """Return the latest mtime of `path` and of what it has."""
    return max(p.lstat().st_mtime for p in [path, *(path.rglob("*") if path.is_dir() else [])])


def _builds(
    project: Project, keys: list[dict[str, str]], names: list[str] | None, *, current: bool, since: float
) -> dict[str, list[Path]]:
    """Return the builds of the platform of `names`, or of all, whatever their signers: the outdated ones, of none of
    the `keys`, unused since `since`, and the current ones too with `current`. A removed build is fetched again from
    the remote storage, or built again.
    """
    removal = {}
    for tree in _build_trees(project):
        packages = list(tree.glob("*")) if names is None else [tree / name for name in names if (tree / name).exists()]
        for pkg in packages:
            for build in pkg.iterdir():
                up_to_date = build.name in {k.get(pkg.name) for k in keys}
                if current if up_to_date else build.stat().st_mtime < since:
                    removal.setdefault(f"{'current' if up_to_date else 'outdated'} builds", []).append(build)
    return removal


def _caches(project: Project, names: list[str] | None, retention: Retention) -> dict[str, list[Path]]:
    """Return the build trees, compiler caches and caches of dune of `names`, or of all the packages, unused since the
    retention, from their markers, see Project.used(), and for the compiler caches the start of their last build; then
    the entries unused since the retention of the compiler caches kept.
    """
    found: dict[str, list[Path]] = {}
    for what, directory in (("build trees", "build"), ("compiler caches", "ccache"), ("caches of dune", "dune-cache")):
        caches = list((project.state / directory).glob("*")) if names is None else [
            project.state / directory / name for name in names
        ]  # fmt: skip
        found[what] = [
            cache
            for cache in caches
            if cache.is_dir()
            and retention.unused(
                project.state / LAST_USE / directory / cache.name,
                *([cache / ccache.LAST_BUILD] if directory == "ccache" else []),
            )
        ]
        if directory == "ccache":
            found["old compiler cache entries"] = [
                entry
                for cache in caches
                if cache.is_dir() and cache not in found[what]
                for entry, date in ccache.entries_dated(cache).items()
                if date < retention.since
            ]
    return found


def _other_isos(project: Project, isos: set[str], since: float) -> tuple[list[Path], list[Path]]:
    """Return the ISOs of the cache but `isos`, and those of .xcraft/iso of theirs, or of none and unused since
    `since`.
    """
    ours = re.compile(rf"-{re.escape(project.arch)}(-netinstall)?(-partial)?\.iso$")
    trees = list((project.state / "cache/isos" / project.arch).glob("*"))
    images = {t.name: (t / "image.iso").stat().st_ino for t in trees if (t / "image.iso").exists()}
    kept = {inode for name, inode in images.items() if name in isos}
    named = [
        iso
        for iso in (project.state / "iso").glob("*.iso")
        if ours.search(iso.name)
        and (inode := iso.stat().st_ino) not in kept
        and (inode in images.values() or iso.stat().st_mtime < since)
    ]
    return [t for t in trees if t.name not in isos], named


DOWNLOADS = ("checks", "upstream", "rpms", "srpms", "extra", "keys", "installroots")
"""The caches of .xcraft/cache/ of the checks and downloads, each dated as a whole, see Project.used()."""


def routine_removal(
    project: Project,
    keys: list[dict[str, str]],
    names: list[str] | None = None,
    *,
    isos: set[str],
    current: bool = False,
    retention: Retention = ANY_AGE,
) -> dict[str, list[Path]]:
    """Return the cleanup of the checkout, of what xcraft did not use since the retention: of `names`, or of all the
    packages with what they share. The build trees, compiler caches, or their old entries, and caches of dune, the
    outdated builds; then, for all the packages, the temporary files, the local repositories and snapshot, the metadata
    of the specs and the resolutions but those this process read, the rebuilds that differ, the rpmdbs, the results of
    the checks, the requirements and the downloads of the upstream packages, the ISOs but those of `isos`, and the logs
    of the packages removed. With `current`, the current builds, metadata and ISOs too.
    """
    state, since = project.state, retention.since
    removal = {**_caches(project, names, retention), **_builds(project, keys, names, current=current, since=since)}
    if names is not None:
        return _existing(removal)
    # the current ones, once the project is prepared, but with `current`
    read = set() if current else specs_read() | resolutions_read()
    used = {t.name for t in (state / "cache/isos" / project.arch).glob("*") if t.stat().st_mtime >= since}
    trees, named = _other_isos(project, used if current else isos | used, since)
    return _existing({
        "temporary files": [
            p for p in [*(p for p in (state / "build").glob("*") if not p.is_dir()), *(state / "tmp").glob("*")]
            if _newest(p) < since
        ],
        # with hard links to the files of the builds of all the packages
        "local repositories": [
            state / d for d in ("repo", "repos", "publish") if retention.unused(state / LAST_USE / d)
        ],
        **removal,
        "outdated ISOs": trees,
        "ISOs in .xcraft/iso": named,
        "outdated metadata": [
            p
            for d in ("specs", "resolved")
            for p in (state / "cache" / d / project.arch).glob("*.json")
            if p not in read and p.stat().st_mtime < since
        ],
        "rebuilds that differ": [p for p in (state / "reproduce").glob("*") if _newest(p) < since],
        "outdated rpmdbs": [p for p in (state / "cache/rpmdb").glob("*") if p.stat().st_mtime < since],
        "checks and downloads": [
            state / "cache" / d for d in DOWNLOADS if retention.unused(state / LAST_USE / "cache" / d)
        ],
        # but those of the steps, like _resolve.log
        "logs": [
            log
            for log in (state / "logs").glob("[!_]*.log")
            if log.stem not in project.package_dirs and log.stat().st_mtime < since
        ],
    })  # fmt: skip


def sources_removal(project: Project, since: float = math.inf) -> tuple[dict[str, list[Path]], int]:
    """Return the source archives no package of the checkout has, unused since `since`, which the remote storage can
    give again, see refetchable_sources(), and how many others are kept.
    """
    manifests = [d / "sources" for d in project.package_dirs.values() if (d / "sources").exists()]
    had = {digest for manifest in manifests for digest in read_manifest(manifest).values()}
    unused = [d for d in project.source_cache.glob("*") if d.name not in had and d.stat().st_mtime < since]
    refetchable = refetchable_sources(project, unused)
    return _existing({"source archives": refetchable}), len(unused) - len(refetchable)


def remove(project: Project, removal: dict[str, list[Path]]) -> None:
    """Remove what `removal` has, with the markers of their uses, then the directories of the packages left without
    builds.
    """
    for path in (p for paths in removal.values() for p in paths):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        if path.is_relative_to(project.state):
            (project.state / LAST_USE / path.relative_to(project.state)).unlink(missing_ok=True)
    for pkg in (pkg for tree in _build_trees(project) for pkg in tree.glob("*")):
        if not any(pkg.iterdir()):
            pkg.rmdir()


def _image_use(image_id: str) -> Path:
    return pinned.volume(pinned.VOLUME) / IMAGE_USE / image_id


class _Image(BaseModel):
    id: str = Field(alias="Id")
    names: list[str] = Field([], alias="Names")


def _images(*filters: str) -> list[_Image]:
    """Return the images of the machine that match the podman `filters`, an image once by name."""
    args = [a for f in filters for a in ("--filter", f)]
    listed = process.run(["podman", "images", "--format", "json", *args], capture=True).stdout
    return TypeAdapter(list[_Image]).validate_json(listed)


def other_images(kept: set[str], retention: Retention = ANY_AGE) -> list[str]:
    """Return the tags of the images of the machine but `kept`, of images unused since the retention, from the markers
    of their uses, see container._record_use().
    """
    names = [BUILD_IMAGE, *map(side_name, SIDE_IMAGES)]
    return sorted({
        tag
        for image in _images(*(f"reference={n}" for n in names))
        for tag in image.names
        if tag.startswith(tuple(f"{n}:" for n in names)) and tag not in kept and retention.unused(_image_use(image.id))
    })  # fmt: skip


def remove_images(tags: list[str]) -> list[str]:
    """Remove the images `tags`, and return those removed: not those of running containers."""
    return [tag for tag in tags if not process.run(["podman", "rmi", tag], check=False, capture=True).returncode]


def untagged_images(retention: Retention = ANY_AGE) -> list[str]:
    """Return the images xcraft built that lost their tag, unused since the retention: replaced, or left by an
    interrupted build. Removing one removes its layers, which podman build keeps without the label.
    """
    return sorted(i.id for i in _images("dangling=true", f"label={IMAGE_LABEL}") if retention.unused(_image_use(i.id)))


def forget_removed_images() -> None:
    """Remove the markers of the uses of the images that no longer exist."""
    listed = process.run(["podman", "images", "--all", "--no-trunc", "--format", "{{.Id}}"], capture=True).stdout
    ids = {i.removeprefix("sha256:") for i in listed.split()}
    for marker in (pinned.volume(pinned.VOLUME) / IMAGE_USE).glob("*"):
        if marker.name not in ids:
            marker.unlink(missing_ok=True)
