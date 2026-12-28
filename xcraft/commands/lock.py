"""xcraft lock."""

from __future__ import annotations

import contextlib
import shlex
from typing import TYPE_CHECKING, Annotated

import typer
from rich.table import Table

from xcraft.buildenv import resolution
from xcraft.buildenv.buildlock import builds_path, load_builds, set_records
from xcraft.buildenv.lock import Lock, load_lock, lock_path, save_lock
from xcraft.buildenv.resolution import latest_versions, upstream_sources
from xcraft.builds.scheduler import update_build_ids
from xcraft.commands import complete_arch, complete_upstream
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
        console.print(f"[yellow]{source}[/]{binaries}: upstream has not published a source RPM for {version}{kept}.")
    if changed:
        table = Table("source", "locked", "latest", "binaries", box=None, pad_edge=False, header_style="bold")
        for source, version in changed.items():
            table.add_row(source, *changed_version(current.sources[source], version), _binaries(current, source))
        print_wide(table)
    if not write:
        command = shlex.join(["xcraft", "lock", "--update", *packages])
        if changed:
            console.print(f"Source packages with version changes: {len(changed)}")
            hint("To apply updates and refresh checksums, run ", command)
        else:
            # not what other contents of the same versions the repositories may have, which only --update pins
            console.print("No version changes found.")
            hint("To refresh checksums and apply any new updates, run ", command)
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
        console.print(f"Updated checksums without changing versions: {', '.join(repinned)}")
    console.print(f"Source packages with updated versions: {len(changed)}")
    return len(changed) + len(repinned)


def _values(option: str, values: list[str] | None, *, none: bool) -> list[str] | None:
    """Return the `values` of --<option>, or none with --no-<option>, or None without either."""
    if values and none:
        msg = f"Choose either --{option} or --no-{option}."
        raise typer.BadParameter(msg)
    return [] if none else values


def _set(name: str, arch: str | None, values: dict[str, list[str] | None]) -> None:
    """Set the dependencies of `name` on `arch`, for xcraft lock --set."""
    if not (given := {kind: v for kind, v in values.items() if v is not None}):
        msg = (
            "With --set, specify --requires, --provides or --buildrequires, or use the corresponding --no- option "
            "to record an empty list."
        )
        raise typer.BadParameter(msg)
    try:
        set_records(Project.find(arch), name, given)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e


_RECORD_PANEL = "Recording dependencies"
"""The panel of the options of --set, in the help."""


def _recorded(kind: str, metavar: str, what: str) -> object:
    return typer.Option(
        f"--{kind}",
        metavar=metavar,
        help=f"With --set, replace the list of {what}. Repeat for each entry.",
        rich_help_panel=_RECORD_PANEL,
    )


def _no(kind: str, what: str) -> object:
    return typer.Option(f"--no-{kind}", help=f"With --set, clear the list of {what}.", rich_help_panel=_RECORD_PANEL)


def lock(
    packages: Annotated[
        list[str] | None,
        typer.Argument(
            help="Upstream source or binary package names. Use with --outdated or --update. Omit to select all "
            "locked packages.",
            show_default=False,
            autocompletion=complete_upstream,
        ),
    ] = None,
    update: Annotated[bool, typer.Option("--update", help="Update eligible versions and refresh checksums.")] = False,
    outdated: Annotated[
        bool,
        typer.Option(
            "--outdated",
            help="Show version changes without saving. Exit 1 for version changes and 0 for no changes or checksum "
            "changes alone. Incompatible with --update.",
        ),
    ] = False,
    set_: Annotated[
        str | None,
        typer.Option(
            "--set",
            metavar="NAME",
            help="Record dependencies for one project package. Use a binary name for Requires and Provides or a "
            "source name for dynamic BuildRequires. Omitted fields stay unchanged.",
            rich_help_panel=_RECORD_PANEL,
        ),
    ] = None,
    arch: Annotated[
        str | None,
        typer.Option(
            help="With --set, select the RPM architecture to update. Defaults to $XCRAFT_ARCH, then a native platform, "
            "then the first configured platform.",
            show_default=False,
            autocompletion=complete_arch,
        ),
    ] = None,
    requires: Annotated[list[str] | None, _recorded("requires", "PACKAGE", "required packages")] = None,
    no_requires: Annotated[bool, _no("requires", "required packages")] = False,
    provides: Annotated[list[str] | None, _recorded("provides", "CAPABILITY", "provided capabilities")] = None,
    no_provides: Annotated[bool, _no("provides", "provided capabilities")] = False,
    buildrequires: Annotated[
        list[str] | None, _recorded("buildrequires", "CAPABILITY", "dynamic BuildRequires")
    ] = None,
    no_buildrequires: Annotated[bool, _no("buildrequires", "dynamic BuildRequires")] = False,
) -> None:
    """Inspect the locks or update upstream packages.

    Without options, summarize xcraft.lock and xcraft.builds. Use --outdated to preview version changes. Use
    --update to apply them and refresh SHA-256 checksums, even for unchanged versions.

    xcraft checks all architectures natively. It selects the newest version that all architectures have and that has
    a published source RPM, ignoring release_suffixes from xcraft.toml. Builds reject upstream files that no longer
    match their pins.

    If a build with --locked reports new dependencies, use the suggested --set commands to record them in
    xcraft.builds. Each command updates one architecture and preserves the others, including inherited values. You
    can apply the commands in any order.
    """
    if set_:
        if packages or update or outdated:
            conflicts = {"package names": packages, "--update": update, "--outdated": outdated}
            omit = ", ".join(arg for arg, given in conflicts.items() if given)
            msg = f"--set records dependencies for one package. Omit {omit}."
            raise typer.BadParameter(msg)
        values = {
            "requires": _values("requires", requires, none=no_requires),
            "provides": _values("provides", provides, none=no_provides),
            "buildrequires": _values("buildrequires", buildrequires, none=no_buildrequires),
        }
        _set(set_, arch, values)
        return
    options = {
        "--arch": arch,
        "--requires": requires,
        "--provides": provides,
        "--buildrequires": buildrequires,
        "--no-requires": no_requires,
        "--no-provides": no_provides,
        "--no-buildrequires": no_buildrequires,
    }
    if supplied := [option for option, given in options.items() if given]:
        msg = f"Only valid with --set: {', '.join(supplied)}."
        if outdated or update:
            msg += f" Remove {', '.join(supplied)} to {'check' if outdated else 'update'} all architectures."
        raise typer.BadParameter(msg)
    if packages and not (update or outdated):
        msg = "With package names, specify either --update or --outdated."
        raise typer.BadParameter(msg)
    if update and outdated:
        msg = "Choose --outdated to preview version changes or --update to apply updates."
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
        f"{builds_path(project).relative_to(project.root)}: build IDs for {len(builds.ids)} packages, what rpm "
        f"generated for {len(builds.requires.shared)} binary packages and dynamic BuildRequires for "
        f"{len(builds.buildrequires.shared)} packages."
    )
