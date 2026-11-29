"""xcraft lock."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft.buildenv import resolution
from xcraft.buildenv.buildlock import builds_path, load_builds
from xcraft.buildenv.lock import load_lock, lock_path, save_lock
from xcraft.buildenv.resolution import latest_versions, upstream_sources
from xcraft.builds.scheduler import update_build_ids
from xcraft.commands import complete_upstream
from xcraft.display import console, hint
from xcraft.project import Project


def _update(project: Project, packages: list[str], *, write: bool) -> int:
    """Update the lock, for the `packages`, all by default, or only show what would change without `write`, and return
    the number of changes.
    """
    resolution.expire_metadata(project)  # for the versions the repositories have now
    # first, as it may lock them
    sources = upstream_sources(project, packages) if packages else sorted(load_lock(project).sources)
    current = load_lock(project)
    # the latest versions whose source packages are published, older ones when the locked ones have none
    chosen, held = latest_versions(project, sources)
    changed = {s: v for s, v in chosen.items() if v != current.sources[s]}
    for source, version in sorted(held.items()):
        kept = current.sources[source]
        kept = f", kept at {kept}" if source not in changed and kept != version else ""
        console.print(f"[yellow]{source}[/] {version}: its source package is not published{kept}")
    for source, version in changed.items():
        console.print(f"[bold]{source}[/] {current.sources[source]} -> {version}")
    if not write:
        if changed:
            console.print(f"{len(changed)} to update")
            hint("", "xcraft lock --update", " updates them")
        else:
            # not what other contents of the same versions the repositories may have, which only --update pins
            console.print("versions up to date, not looking for other contents of the same versions")
            hint("", "xcraft lock --update", " looks for them too")
        return len(changed)
    current = load_lock(project)  # which may have locked new ones
    current.sources |= changed
    save_lock(project, current)
    resolution.prepare(project, repin=set(sources))  # the images and build roots of the updated packages, pinned again
    update_build_ids(project)  # the packages built with them get new numbers
    pins = {arch: dict(pins) for arch, pins in current.binaries.items()}
    repinned = sorted(
        f"{name} ({arch})"
        for arch, now in load_lock(project).binaries.items()
        for name, pin in now.items()
        if pin.source not in changed and pins.get(arch, {}).get(name, pin) != pin
    )
    if repinned:
        console.print(f"pinned again, of the same versions: {', '.join(repinned)}")
    console.print(f"{len(changed)} updated")
    return len(changed) + len(repinned)


def lock(
    packages: Annotated[
        list[str] | None,
        typer.Argument(
            help="Upstream packages to update, binary or source names. All by default.",
            show_default=False,
            autocompletion=complete_upstream,
        ),
    ] = None,
    update: Annotated[bool, typer.Option("--update", help="Update locked packages to their latest versions.")] = False,
    outdated: Annotated[
        bool,
        typer.Option(
            "--outdated", help="Show the versions --update would change, without changing them, and fail then."
        ),
    ] = False,
) -> None:
    """Show the locked upstream packages and the build IDs of ours, or update the upstream ones with --update.

    --update takes the latest version all the architectures have, but the suffixes of the releases of release_suffixes
    in xcraft.toml, whose source package is published, which publishing needs, looking for them natively, on any
    machine, and pins their binary packages again, by their SHA-256, even in the same versions, like those published
    again. Otherwise, the pinned packages are kept, whatever the repositories have now: a build fails rather than
    getting other ones. --outdated, for CI, fails when an update would change the versions in the lock: not when it
    would only pin other contents of the same versions, which only --update looks for.
    """
    if packages and not (update or outdated):
        msg = "packages to update need --update or --outdated"
        raise typer.BadParameter(msg)
    project = Project.find()
    if update or outdated:
        project.frozen = not update  # --outdated only reads the lock, like for CI
        with project.exclusive():
            changed = _update(project, packages or [], write=update)
        if outdated:
            raise typer.Exit(1 if changed else 0)
        return
    builds = load_builds(project)
    console.print(
        f"{lock_path(project).relative_to(project.root)}: {len(load_lock(project).sources)} upstream source packages"
    )
    console.print(
        f"{builds_path(project).relative_to(project.root)}: the build IDs of {len(builds.ids)} packages, what rpm "
        f"generated for {len(builds.requires.shared)} binary packages of ours, the dynamic BuildRequires of "
        f"{len(builds.buildrequires.shared)} packages"
    )
