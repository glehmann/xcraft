"""xcraft lock."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Annotated

import typer
from rich.table import Table

from xcraft.buildenv import resolution
from xcraft.buildenv.buildlock import builds_path, load_builds
from xcraft.buildenv.lock import Lock, load_lock, lock_path, save_lock
from xcraft.buildenv.resolution import latest_versions, upstream_sources
from xcraft.builds.scheduler import update_build_ids
from xcraft.commands import complete_upstream
from xcraft.display import changed_version, console, hint, print_wide
from xcraft.project import Project, write_atomically

if TYPE_CHECKING:
    from collections.abc import Generator

SHOWN = 4
"""The binary packages shown of a source package, at most."""


def _binaries(lock: Lock, source: str) -> str:
    """Return the binary packages locked of `source`, which may be few of them."""
    names = sorted({name for pins in lock.binaries.values() for name, pin in pins.items() if pin.source == source})
    more = [f"and {len(names) - SHOWN} more"] if len(names) > SHOWN else []
    return ", ".join([*names[:SHOWN], *more])


@contextlib.contextmanager
def _unchanged_on_failure(project: Project) -> Generator[None]:
    """Put the lock and xcraft.builds back as they were when what is done meanwhile fails, or is interrupted."""
    paths = (lock_path(project), builds_path(project))
    before = {path: path.read_text() for path in paths if path.exists()}
    try:
        yield
    except BaseException:
        for path in paths:
            if path in before:
                write_atomically(path, before[path])
            else:
                path.unlink(missing_ok=True)
        raise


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
        binaries = f" ({names})" if (names := _binaries(current, source)) not in ("", source) else ""
        kept = f", kept at {kept}" if source not in changed and kept != version else ""
        console.print(f"[yellow]{source}[/]{binaries} {version}: upstream has not published the source RPM{kept}")
    if changed:
        table = Table("source", "locked", "latest", "binaries", box=None, pad_edge=False, header_style="bold")
        for source, version in changed.items():
            table.add_row(source, *changed_version(current.sources[source], version), _binaries(current, source))
        print_wide(table)
    if not write:
        if changed:
            console.print(f"{len(changed)} to update")
            hint("apply these updates with ", "xcraft lock --update")
        else:
            # not what other contents of the same versions the repositories may have, which only --update pins
            console.print("locked versions are up to date")
            hint("pin new contents of the same versions with ", "xcraft lock --update")
        return len(changed)
    current = load_lock(project)  # which may have locked new ones
    current.sources |= changed
    save_lock(project, current)
    resolution.prepare(project, repin=set(sources))  # the images and build roots of the updated packages, again
    update_build_ids(project)  # the packages built with them get new numbers
    pins = {arch: dict(pins) for arch, pins in current.binaries.items()}
    repinned = sorted(
        f"{name} ({arch})"
        for arch, now in load_lock(project).binaries.items()
        for name, pin in now.items()
        if pin.source not in changed and pins.get(arch, {}).get(name, pin) != pin
    )
    if repinned:
        console.print(f"updated checksums without changing versions: {', '.join(repinned)}")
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
            "--outdated",
            help="Show the versions --update would change, without changing them, and fail then. Not with --update.",
        ),
    ] = False,
) -> None:
    """Summarize the locks, update their upstream packages with --update, or check for newer ones with --outdated.

    --update takes the latest version all the architectures have, ignoring the release_suffixes of xcraft.toml, whose
    source package is published, looking for them natively, on any machine, and pins its binary packages again by their
    SHA-256, even in the same version, like a package published again. Without it, the pins stay whatever the
    repositories have now: a build fails rather than use other packages. --outdated, for CI, fails when --update would
    change versions, not when it would only pin new contents of the same versions.
    """
    if packages and not (update or outdated):
        msg = "specify --update or --outdated when passing package names"
        raise typer.BadParameter(msg)
    if update and outdated:
        msg = "--update and --outdated cannot be used together"
        raise typer.BadParameter(msg)
    project = Project.find()
    if update or outdated:
        project.frozen = not update  # --outdated only reads the lock, like for CI
        with project.exclusive(), _unchanged_on_failure(project):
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
