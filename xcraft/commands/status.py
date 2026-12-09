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
    triggers,
    untested,
)
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import Arch, Dev, Final, Maintenance, dev_ident, package_argument, prepared_project
from xcraft.display import console, hint, print_wide, warn
from xcraft.machines import builders

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project

_STYLES = {
    "error": "red",
    "building": "yellow",
    "queued": "cyan",
    "untested": "bright_yellow",
    "ready": "green",
    "built there": "blue",
    "fetchable": "bright_green",
    "outdated": "magenta",
    "missing": "dim",
}


Inputs = Annotated[
    bool,
    typer.Option(
        "--inputs",
        help="Show instead what the build keys of the packages are computed from, as hashed: see docs/build-keys.md.",
        hidden=True,  # for checking the keys, not for the packagers
    ),
]

Full = Annotated[bool, typer.Option("--full", help="Show the ready packages too.")]

Local = Annotated[
    bool,
    typer.Option("--local", help="Without asking the remote storage which builds it has: shown outdated or missing."),
]


def _show_inputs(project: Project, names: list[str]) -> None:
    """Show the build keys of the packages `names`, with their build IDs and what the keys are computed from, as JSON:
    a key is the SHA-256 of its inputs, as JSON, keys sorted, then a NUL and the name of its package. The image the
    specs were parsed in, which depends on the machine, is shown too, but not in the keys.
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
    """Return the builds of the builder of the architecture of `project`, if any: those running, and those of the
    builds `missing` here which it made, see builders.on_builder(): the builds there, of xcraft build, are not shown
    here otherwise, until they come back.
    """
    if not (name := builders.builders().get(project.arch)):
        return builders.OnBuilder(set(), [], set())
    try:
        return builders.on_builder(project, name, missing)
    except (OSError, subprocess.CalledProcessError) as e:
        warn(f"the builds of {name} are unknown: {escape(str(e))}")
        return builders.OnBuilder(set(), [], set())


def _stored(
    project: Project,
    names: list[str],
    keys: dict[str, str],
    builds: dict[str, Path],
    there: builders.OnBuilder,
    queue: list[str],
) -> set[str]:
    """Return those of the builds of `names` the remote storage has, asked for those neither here nor coming: not the
    development builds, which it never has. Nothing when it cannot be asked.
    """
    asked = [
        n
        for n in names
        if not builds[n].exists()
        and n not in there.built
        and n not in there.building
        and n not in queue
        and not is_dev_build(keys[n])
    ]
    if not asked or not project.config.remote:
        return set()
    found = scheduler.stored(project, asked, keys)
    return {n for n in asked if found.get(f"{n}/{keys[n]}")}


def _state(
    project: Project, name: str, build: Path, there: builders.OnBuilder, queue: list[str], stored: set[str]
) -> str:
    """Return the state of the package `name`, of `build`, see status(): the first which holds, checked in turn."""
    checks = {
        "error": lambda: bool(project.packages[name].error),
        "building": lambda: progress.building(project, name) or name in there.building,
        "queued": lambda: name in queue,
        "untested": (build / NOCHECK).exists,
        "ready": build.exists,
        "built there": lambda: name in there.built,
        "fetchable": lambda: name in stored,
    }
    return next(
        (state for state, check in checks.items() if check()),
        "outdated" if has_normal_build(project, name) else "missing",
    )


def status(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Packages to show, those not ready by default.")] = None,
    dev: Dev = None,
    final: Final = False,
    arch: Arch = None,
    with_inputs: Inputs = False,
    full: Full = False,
    local: Local = False,
    _maintenance: Maintenance = None,
) -> None:
    """Show the version and build state of the packages not ready, of the given ones, or of all with --full, and how
    many are in each state.

    The version has the build number, and the development build suffix of those whose build ID is not the main branch's,
    unless --final. The states: error (the spec cannot be parsed), building, queued (by a running build, here or on the
    builder of the architecture), untested (built with --nocheck, in the cache, which
    a build without it makes again), ready (built or fetched, in the cache), built there (on the builder, not back yet),
    fetchable (in the remote storage, not asked with --local, for xcraft build to fetch), outdated (only older versions
    are, with the packages it is built against whose change triggered it, when its own directory did not change), and
    missing.

    It changes nothing of the project: the locks, build IDs included, are updated in memory only, for the right build
    keys, and saved by the next command changing the project, which may run meanwhile, like xcraft build --ids, which a
    hint gives then.
    """
    ident = dev_ident(ctx, dev, final=final)
    project = prepared_project(packages, arch=arch, readonly=True)
    if with_inputs:
        _show_inputs(project, sorted(set(packages or project.packages)))
        return
    renumbered, conflicted = [], sorted(project.conflicted)
    try:
        renumbered = buildid.update(project)
    except buildid.BuildIdError as e:
        warn(escape(str(e)))
    hashes = buildkey.directories(project)
    keys = dev_keys(project, ident, hashes)[0]
    shown = sorted(set(packages or project.packages))
    builds = {name: cached_build(project, name, keys[name]) for name in shown}
    there = _on_builder(project, {name: build for name, build in builds.items() if not build.exists()})
    queue = [
        name
        for name in [*progress.queued(project), *there.queued]
        if name in keys  # not those of another checkout of the builder's, like of a package removed here
        and (untested(project, name, keys[name]) or not cached_build(project, name, keys[name]).exists())
    ]
    stored = _stored(project, shown, keys, builds, there, queue) if not local else set()
    table = Table(box=None, pad_edge=False, show_header=False)
    states = Counter[str]()
    for name in shown:
        package = project.packages[name]
        evr = (
            package.suffixed(e, e, release_suffix(keys[name]))
            if (e := package.binaries[0].evr if package.binaries else "")
            else ""
        )
        state = _state(project, name, builds[name], there, queue, stored)
        states[state] += 1
        if state == "ready" and not (full or packages):
            continue
        detail = f" {queue.index(name) + 1}/{len(queue)}" if state == "queued" else ""
        if state == "outdated" and (by := triggers(project, name, keys, hashes)):
            detail = f" (triggered by {', '.join(by)})"
        table.add_row(name, evr, f"[{_STYLES[state]}]{state}{detail}[/]")
    if table.row_count:
        print_wide(table)
    console.print(", ".join(f"[{_STYLES[state]}]{states[state]} {state}[/]" for state in _STYLES if states[state]))
    if changed := sorted(
        path.name for path, text in project.written.items() if not path.exists() or text != path.read_text()
    ):
        hint(
            "",
            f"xcraft build --ids{f' --arch {arch}' if arch else ''}",
            f" saves the changes of {' and '.join(changed)}"
            + (f": the build IDs of {', '.join(renumbered)}" if renumbered else "")
            + (
                f", numbered again for the merge conflicts of xcraft.builds, of {', '.join(conflicted)}"
                if conflicted
                else ""
            ),
        )
