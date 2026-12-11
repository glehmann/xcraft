"""Building packages again, to check that their builds are reproducible: the same packages from the same inputs."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

from xcraft.buildenv.graph import build_order
from xcraft.builds import ccache, checks, scheduler
from xcraft.builds.cache import BuildError, cached_build, cached_builds, release_suffix

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project

DIR = "reproduce"
"""The directory of the project's state keeping the rebuilds which differ from their builds, by package."""


def reproduce(
    project: Project,
    names: list[str],
    *,
    dev: str | None,
    nocheck: bool,
    verbose: bool,
    with_caches: bool = False,
    times: int = 1,
) -> dict[str, list[str]]:
    """Build the packages `names` again, each alone, `times` times, or until a rebuild differs, against the same
    builds of their dependencies, without their compiler caches, but `with_caches`, and return how the rebuild of
    each differs from its build, see checks.compare(): nothing when the same each time. With the caches, what they
    cache is the same by construction, copied from them: only the rest is checked, like the links and the packaging,
    quickly.

    Their builds, and those of what they need, must be ready: cached, or in the remote storage, which they are fetched
    from, with the development builds `dev`, if any, and without the tests of their specs with `nocheck`. They are
    never built first, which would only make the build to compare with: the rebuild is the only one. The builds stay,
    and the rebuilds are dropped, but those which differ, kept in .xcraft/reproduce/<name>/again, to see how.
    """
    results, keys, _ = scheduler.build(project, names, dev=dev, nocheck=nocheck, verbose=verbose, build_missing=False)
    if failed := sorted(r.name for r in results if r.failed):
        msg = (
            f"the builds of {', '.join(failed)} are neither cached nor in the remote storage, so they can't be "
            "reproduced: run xcraft build"
        )
        raise BuildError(msg)
    found: dict[str, list[str]] = {}
    for name in build_order(project.deps, names, with_deps=False):
        for _ in range(times):
            found[name] = _again(
                project,
                name,
                keys[name],
                dev=dev,
                nocheck=nocheck,
                verbose=verbose,
                with_caches=with_caches,
                width=max(map(len, names)),
            )
            if found[name]:
                break
    return found


def _put_back(work: Path, aside: list[tuple[Path, Path]]) -> None:
    """Put back what was set `aside` in `work`, by path, with where it was moved."""
    for path, moved in aside:
        moved.rename(path)
    shutil.rmtree(work / "aside", ignore_errors=True)


def _again(
    project: Project,
    name: str,
    key: str,
    *,
    dev: str | None,
    nocheck: bool,
    verbose: bool,
    with_caches: bool,
    width: int,
) -> list[str]:
    """Build `name` again with `key`, its builds of all the signers and its compiler caches, but `with_caches`, set
    aside, the compiler cache of the remote storage fetched then, when there is none, and return how
    it differs from the build of `key`: the rebuild, compared, is dropped, or kept when it differs, and all that was
    set aside is put back. Its lines follow its name, padded to `width`.
    """
    if not (builds := cached_builds(project, name, key)):
        msg = f"{name} has no build {release_suffix(key)} to compare the rebuild with"
        raise BuildError(msg)
    work = project.state / DIR / name
    shutil.rmtree(work, ignore_errors=True)
    others = set(cached_builds(project, name)) - set(builds)
    if with_caches:  # from the remote storage, without one here, like on a runner, as the rebuild fetches nothing
        ccache.fetch_missing(project, name)
    caches = [] if with_caches else [ccache.local_path(project, name)]
    aside: list[tuple[Path, Path]] = []
    try:
        for i, path in enumerate([*builds, *caches]):
            if path.exists():
                (moved := work / "aside" / str(i)).parent.mkdir(parents=True, exist_ok=True)
                aside.append((path, path.rename(moved)))
    except BaseException:  # not to remove the builds not moved yet, as the rebuild below
        _put_back(work, aside)
        raise
    try:
        built = aside[0][1]
        # alone, from the builds of its dependencies, cached: neither fetched, nor reused, nor their compiler caches;
        # even when it reuses the build of the main branch, which is never made again otherwise
        results, keys, _ = scheduler.build(
            project,
            [name],
            with_deps=False,
            dev=dev,
            nocheck=nocheck,
            verbose=verbose,
            fetch="none",
            reuse=False,
            dune_cache=with_caches,
            again=True,
            width=width,
        )
        if any(r.failed for r in results):
            return ["the rebuild failed"]
        if keys[name] != key:
            return [f"the rebuild changed what the lock records, and so its key: {release_suffix(keys[name])}"]
        again = cached_build(project, name, key)
        if found := checks.compare(project, name, (built, release_suffix(key)), (again, release_suffix(key))):
            again.rename(work / "again")
        return found
    finally:
        # the rebuild, whatever its key, and its compiler caches
        for path in [*(build for build in cached_builds(project, name) if build not in others), *caches]:
            shutil.rmtree(path, ignore_errors=True)
        _put_back(work, aside)
