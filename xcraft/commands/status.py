"""xcraft status."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape
from rich.table import Table

from xcraft.buildenv.container import image_tag
from xcraft.builds import buildid, buildkey, progress, scheduler
from xcraft.builds.cache import (
    NOCHECK,
    cached_build,
    has_normal_build,
    is_dev_build,
    release_suffix,
    unchecked,
)
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import Arch, Dev, Final, dev_ident, package_argument, prepared_project
from xcraft.display import console, hint, print_wide, warn
from xcraft.machines import builders

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project

_STYLES = {
    "error": "red",
    "building": "yellow",
    "unchecked": "bright_yellow",
    "queued": "cyan",
    "built remotely": "blue",
    "ready": "green",
    "fetchable": "bright_green",
    "outdated": "magenta",
    "missing": "dim",
}


Inputs = Annotated[
    bool,
    typer.Option(
        "--inputs",
        help="Show the inputs hashed for each build key. See docs/build-keys.md.",
        hidden=True,  # for checking the keys, not for the packagers
    ),
]

Full = Annotated[bool, typer.Option("--full", help="Include ready packages.")]

Local = Annotated[
    bool,
    typer.Option(
        "--local",
        help="Skip remote storage checks. xcraft still checks the configured builder. Fetchable builds "
        "may appear outdated or missing.",
    ),
]


def _show_inputs(project: Project, names: list[str]) -> None:
    """Show the build keys of `names` as JSON, with their build IDs and inputs: a key is the SHA-256 of its inputs, as
    JSON with sorted keys, then a NUL and the name of its package. The image the specs were parsed in is shown too, but
    not in the keys.
    """
    shown: dict[str, dict[str, list[object]]] = {}
    ids, parsed_in = buildid.compute(project, buildid.base(project), shown=shown), image_tag(project.on_host())
    console.file.write(
        json.dumps(
            {
                name: {
                    "key": buildkey.key(shown[name], name),
                    "build ID": ids[name].text(),
                    "inputs": shown[name],
                    "specs parsed in": parsed_in,
                }
                for name in names
            },
            indent=1,
            sort_keys=True,
        )
        + "\n"
    )


def _on_builder(project: Project, missing: dict[str, Path]) -> builders.OnBuilder:
    """Return the builds of the builder of the architecture, if any: those running, and those `missing` here that it
    made, which do not show here until they come back.
    """
    if name := builders.builders().get(project.arch):
        try:
            return builders.on_builder(project, name, missing)
        except (OSError, subprocess.CalledProcessError) as e:
            warn(f"Build availability on {name} is unknown: {escape(str(e))}")
    return builders.OnBuilder(set(), [], set())


def _stored(
    project: Project,
    names: list[str],
    keys: dict[str, str],
    builds: dict[str, Path],
    there: builders.OnBuilder,
    queue: list[str],
) -> set[str]:
    """Return the builds of `names` the remote storage has, asked for those neither here nor coming, but the development
    builds. Nothing when it cannot be asked.
    """
    coming = {*there.built, *there.building, *queue}
    asked = [n for n in names if not (builds[n].exists() or n in coming or is_dev_build(keys[n]))]
    if not asked or not project.config.remote:
        return set()
    return {n for n, found in scheduler.stored(project, asked, keys).items() if found}


def _state(
    project: Project, name: str, build: Path, there: builders.OnBuilder, queue: list[str], stored: set[str]
) -> str:
    """Return the state of the package `name`, of `build`, see status(): the first which holds, checked in turn."""
    checks = {
        "error": lambda: bool(project.packages[name].error),
        "building": lambda: progress.building(project, name) or name in there.building,
        "queued": lambda: name in queue,
        "unchecked": (build / NOCHECK).exists,
        "ready": build.exists,
        "built remotely": lambda: name in there.built,
        "fetchable": lambda: name in stored,
    }
    return next(
        (state for state, check in checks.items() if check()),
        "outdated" if has_normal_build(project, name) else "missing",
    )


def status(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Show these packages even if they are ready.")] = None,
    dev: Dev = None,
    final: Final = False,
    arch: Arch = None,
    with_inputs: Inputs = False,
    full: Full = False,
    local: Local = False,
) -> None:
    """Show package versions and build states.

    By default, hide ready packages but include them in the totals. Name packages to see their states, or use --full
    to show everything.

    Versions include build numbers. Packages whose build IDs differ from the main branch get a development suffix
    unless you use --final. This command leaves the project unchanged. It calculates lock changes in memory. The
    next command that updates the project can save them, for example xcraft build --ids.

    - [not dim red]error[/]: xcraft could not parse the spec.
    - [not dim yellow]building[/]: a local or remote build is running.
    - [not dim cyan]queued[/]: waiting to build.
    - [not dim bright_yellow]unchecked[/]: built with --nocheck. A normal build rebuilds the package with tests
    enabled.
    - [not dim green]ready[/]: the current build is cached locally.
    - [not dim blue]built remotely[/]: the builder has the build, but the local cache does not.
    - [not dim bright_green]fetchable[/]: the current build is available from a remote.
    - [not dim magenta]outdated[/]: the local cache has an older build.
    - [dim]missing[/]: no build was found in the locations checked.
    """
    ident = dev_ident(ctx, dev, final=final)
    project = prepared_project(packages, arch=arch, readonly=True)
    shown = sorted(set(packages or project.packages))
    if with_inputs:
        _show_inputs(project, shown)
        return
    renumbered, conflicted = [], sorted(project.conflicted)
    try:
        renumbered = buildid.update(project)
    except buildid.BuildIdError as e:
        warn(escape(str(e)))
    keys = dev_keys(project, ident)[0]
    builds = {name: cached_build(project, name, keys[name]) for name in shown}
    there = _on_builder(project, {name: build for name, build in builds.items() if not build.exists()})
    queue = [
        name
        for name in [*progress.queued(project), *there.queued]
        if name in keys  # not those of another checkout of the builder's, like of a package removed here
        and (unchecked(project, name, keys[name]) or not cached_build(project, name, keys[name]).exists())
    ]
    stored = _stored(project, shown, keys, builds, there, queue) if not local else set()
    table = Table(box=None, pad_edge=False, show_header=False)
    states = Counter[str]()
    for name in shown:
        package = project.packages[name]
        evr = package.binaries[0].evr if package.binaries else ""
        evr = package.suffixed(evr, evr, release_suffix(keys[name])) if evr else ""
        state = _state(project, name, builds[name], there, queue, stored)
        states[state] += 1
        if state == "ready" and not (full or packages):
            continue
        detail = f" {queue.index(name) + 1}/{len(queue)}" if state == "queued" else ""
        table.add_row(name, evr, f"[{_STYLES[state]}]{state}{detail}[/]")
    if table.row_count:
        print_wide(table)
    console.print(", ".join(f"[{_STYLES[state]}]{states[state]} {state}[/]" for state in _STYLES if states[state]))
    if changed := sorted(
        path.name for path, text in project.written.items() if not path.exists() or text != path.read_text()
    ):
        hint(
            f"Pending changes to {' and '.join(changed)}."
            + (f" Build IDs or history: {', '.join(renumbered)}." if renumbered else "")
            + (f" Conflicts in xcraft.builds: {', '.join(conflicted)}." if conflicted else "")
            + " To save the changes, run ",
            f"xcraft build --ids{f' --arch {arch}' if arch else ''}",
        )
