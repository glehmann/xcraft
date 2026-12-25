"""xcraft lock."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Annotated

import typer
from rich.table import Table

from xcraft.buildenv import resolution
from xcraft.buildenv.buildlock import builds_path, load_builds, set_records
from xcraft.buildenv.lock import Lock, load_lock, lock_path, save_lock
from xcraft.buildenv.resolution import latest_versions, upstream_sources
from xcraft.builds.scheduler import update_build_ids
from xcraft.commands import Arch, complete_upstream
from xcraft.display import changed_version, console, hint, print_wide
from xcraft.project import Project, write_atomically

if TYPE_CHECKING:
    from collections.abc import Generator

SHOWN = 4
"""The binary packages shown of a source package, at most."""


def _binaries(lock: Lock, source: str) -> str:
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
    """Update the lock for `packages`, all by default, or only show what would change without `write`, and return the
    number of changes.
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
    current = load_lock(project)  # again: looking for the versions may have locked other packages
    current.sources |= changed
    save_lock(project, current)
    resolution.prepare(project, repin=set(sources))  # the images and build roots of the updated packages, again
    update_build_ids(project)  # the packages built with them get new numbers
    repinned = sorted(
        f"{name} ({arch})"
        for arch, now in load_lock(project).binaries.items()
        for name, pin in now.items()
        if pin.source not in changed and current.binaries.get(arch, {}).get(name, pin) != pin
    )
    if repinned:
        console.print(f"updated checksums without changing versions: {', '.join(repinned)}")
    console.print(f"{len(changed)} updated")
    return len(changed) + len(repinned)


def _values(option: str, values: list[str] | None, *, none: bool) -> list[str] | None:
    """Return the `values` of --<option>, or none with --no-<option>, or None without either."""
    if values and none:
        msg = f"--{option} and --no-{option} cannot be used together"
        raise typer.BadParameter(msg)
    return [] if none else values


def _set(name: str, arch: str | None, values: dict[str, list[str] | None]) -> None:
    """Set the dependencies of `name` on `arch`, for xcraft lock --set."""
    if not (given := {kind: v for kind, v in values.items() if v is not None}):
        msg = "--set needs --requires, --provides or --buildrequires, or their --no- options"
        raise typer.BadParameter(msg)
    try:
        set_records(Project.find(arch), name, given)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e


_RECORD_PANEL = "Recording dependencies"
"""The panel of the options of --set, in the help."""


def _recorded(kind: str, metavar: str, what: str) -> object:
    return typer.Option(
        f"--{kind}", metavar=metavar, help=f"With --set, {what}. Repeat it for several.", rich_help_panel=_RECORD_PANEL
    )


def _no(kind: str) -> object:
    return typer.Option(f"--no-{kind}", help=f"With --set, none of --{kind}.", rich_help_panel=_RECORD_PANEL)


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
    set_: Annotated[
        str | None,
        typer.Option(
            "--set",
            metavar="NAME",
            help="Record what the binary package NAME of ours requires and provides, or the dynamic BuildRequires of "
            "the package NAME, on --arch, as the failures of --locked show.",
            rich_help_panel=_RECORD_PANEL,
        ),
    ] = None,
    arch: Arch = None,
    requires: Annotated[
        list[str] | None, _recorded("requires", "PACKAGE", "a package the requirements resolve to")
    ] = None,
    no_requires: Annotated[bool, _no("requires")] = False,
    provides: Annotated[
        list[str] | None, _recorded("provides", "CAPABILITY", "a capability that other packages require")
    ] = None,
    no_provides: Annotated[bool, _no("provides")] = False,
    buildrequires: Annotated[
        list[str] | None, _recorded("buildrequires", "CAPABILITY", "a dynamic BuildRequires")
    ] = None,
    no_buildrequires: Annotated[bool, _no("buildrequires")] = False,
) -> None:
    """Summarize the locks, update their upstream packages with --update, or check for newer ones with --outdated.

    --update takes the latest version all the architectures have, ignoring the release_suffixes of xcraft.toml, whose
    source package is published, looking for them natively, on any machine, and pins its binary packages again by their
    SHA-256, even in the same version, like a package published again. Without it, the pins stay whatever the
    repositories have now: a build fails rather than use other packages. --outdated, for CI, fails when --update would
    change versions, not when it would only pin new contents of the same versions.

    --set records in xcraft.builds the dependencies that the builds found on an architecture, which CI shows with the
    commands to run when the lock of the builds does not have them. The other architectures keep theirs, even those
    they take from the first one, so the commands of all the architectures give the same lock in any order.
    """
    if set_:
        if packages or update or outdated:
            msg = (
                "--set records the dependencies of one package. Remove the package arguments, --update and --outdated."
            )
            raise typer.BadParameter(msg)
        values = {
            "requires": _values("requires", requires, none=no_requires),
            "provides": _values("provides", provides, none=no_provides),
            "buildrequires": _values("buildrequires", buildrequires, none=no_buildrequires),
        }
        _set(set_, arch, values)
        return
    if arch or requires or provides or buildrequires or no_requires or no_provides or no_buildrequires:
        msg = "--arch, --requires, --provides and --buildrequires need --set, like their --no- options"
        raise typer.BadParameter(msg)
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
