"""xcraft reuse."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft import branches
from xcraft.buildenv.resolution import upstream_sources
from xcraft.builds import buildid, scheduler
from xcraft.commands import BuiltAgainst, Maintenance, package_argument, prepared_project
from xcraft.display import console, hint, warn
from xcraft.project import Project


def _ours(project: Project, names: list[str]) -> dict[str, str]:
    """Return those of `names` that are packages of ours, by package or binary name, with their packages."""
    binaries = {b.name: name for name, package in project.packages.items() for b in package.binaries}
    return {n: n if n in project.packages else binaries[n] for n in names if n in project.packages or n in binaries}


def _show_refused(refused: dict[str, str], branch: str | None) -> None:
    """Warn of the packages not reused, with why, `refused`, and hint how to reuse their builds of `branch` anyway."""
    for name, reason in sorted(refused.items()):
        warn(f"{name}: not reusing its build of {branch}: {reason}")
    if refused:
        hint(
            "when these changes don't need a rebuild either, ",
            f"xcraft reuse {' '.join(sorted(refused))}",
            " keeps their builds anyway",
        )


def reuse(
    packages: Annotated[
        list[str] | None, package_argument("Packages to keep the builds of the main branch of.")
    ] = None,
    built_against: BuiltAgainst = None,
    _maintenance: Maintenance = None,
) -> None:
    """Keep the builds of the main branch for packages whose changes don't need a rebuild, like an ABI-compatible update
    of what they are built against.

    Those of the given packages, whatever changed but their own directories, and of those whose only changes are updates
    of the --built-against packages: upstream ones, like an ABI compatible security fix, or ours they are built against,
    like a fix of xen leaving its interfaces as they are. Their build IDs accept the changes, until they change again.
    The packages built against them keep their builds too, unless they changed otherwise. Say why in the commit.
    """
    if not (packages or built_against):
        msg = "specify a package or use --built-against"
        raise typer.BadParameter(msg)
    packages = packages or []
    project = prepared_project(packages)
    with project.exclusive():
        ours = _ours(project, built_against or [])
        # first, as it may lock them
        upstream = [d for d in built_against or [] if d not in ours]
        sources = upstream_sources(project, upstream) if upstream else []
        refused: dict[str, str] = {}
        changed = buildid.reuse(project, packages, sources, sorted({*ours.values()}), refused)
        ids, branch = buildid.read(project), branches.fork_branch(project)
        forked = base.ids if (base := buildid.base(project)) else {}
        reused = sorted(n for n in {*changed, *packages} if (i := ids.get(n)) and i.accepts)
        missing = scheduler.missing_builds(project, reused) if reused else {}
        for name in sorted({*changed, *packages}):
            if not (i := ids.get(name)):
                continue
            if i.accepts and (arches := missing.get(name)):
                warn(
                    f"{name}: build +b{i.build} of {branch} is neither cached nor in the remote "
                    f"storage for {', '.join(arches)}. A reused build is never rebuilt, so building there fails; bump "
                    "the release instead."
                )
            elif i.accepts:
                console.print(f"[bold]{name}[/]: reusing build +b{i.build} from {branch}")
            elif i.same(forked.get(name)):
                console.print(f"{name}: already uses build +b{i.build} from {branch}")
            elif name in packages and name not in forked:
                warn(f"{name}: new package, no build to reuse from {branch}")
            elif name in packages:
                warn(
                    f"{name}: cannot reuse the build from {branch} because the package files "
                    f"changed. The build number stays +b{i.build}; the build key reflects the current dependencies."
                )
            elif name not in refused:
                console.print(f"{name}: build +b{i.build}")
        _show_refused(refused, branch)
