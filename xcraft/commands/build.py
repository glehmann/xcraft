"""xcraft build."""

from __future__ import annotations

import json
import sys
from collections import Counter
from typing import Annotated

import typer

from xcraft.buildenv.graph import dependents
from xcraft.builds import buildid, buildkey, scheduler
from xcraft.builds.cache import cached_build, previous_duration
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import (
    Arch,
    Dev,
    Final,
    Jobs,
    Key,
    Local,
    Locked,
    Maintenance,
    NoCheck,
    Packages,
    dev_ident,
    package_argument,
    prepared_project,
    sign_builds,
    unprepared_project,
)
from xcraft.display import console, duration, hint
from xcraft.machines import builders
from xcraft.project import Project


def _update_ids(packages: list[str] | None, *, dry_run: bool, locked: bool, arch: str | None) -> None:
    """Update the build IDs of all the packages, for xcraft build --ids, or check them with `locked`."""
    if packages or dry_run:
        msg = "--ids updates the build IDs of all the packages: without packages, nor --dry-run"
        raise typer.BadParameter(msg)
    project = prepared_project(locked=locked, arch=arch)
    with project.exclusive():
        if not scheduler.update_build_ids(project):
            console.print("the build IDs are up to date")


def _estimate(project: Project, name: str) -> str:
    previous = previous_duration(project, name)
    return f" [dim](~{duration(previous)})[/]" if previous else ""


def _show_plan(project: Project, plan: scheduler.Plan) -> None:
    """Show what is to build or fetch in `plan`, and how long it took last time, with how many are cached, or only
    in the remote storage.
    """
    for name in plan.order:
        if name in plan.to_build:
            console.print(f"[bold]build[/]    {name}{_estimate(project, name)}")
        elif name in plan.fetched:
            console.print(f"[dim]fetch[/]    {name}")
    summary = [f"{len(plan.to_build)} to build"]
    if durations := [d for name in plan.to_build if (d := previous_duration(project, name))]:
        summary.append(
            f"~{duration(sum(durations))}"
            + (" for the ones built before" if len(durations) < len(plan.to_build) else "")
        )
    counts = {
        "to fetch": len(plan.fetched),
        "in the remote storage": len(plan.stored - plan.fetched),
        "cached": len(plan.order) - len(plan.to_build) - len(plan.stored),
    }
    console.print(", ".join(summary + [f"{n} {what}" for what, n in counts.items() if n]))


def _build_remotely(
    project: Project, host: str, packages: list[str] | None, options: dict[str, bool | str], ident: str | None
) -> None:
    """Build `packages`, all by default, on the builder `host`, with the `options` of xcraft build given, then check
    that their builds came back, under the keys the builder gives them: without preparing the project here, which may
    build the image of the host, what a builder spares a slow machine.
    """
    if ident is None or options.get("--key"):
        msg = "a builder makes the builds of the developer's key: --final and --key build here, with --local"
        raise typer.BadParameter(msg)
    flags = [o if v is True else f"{o}={v}" for o, v in options.items() if v]
    # --local: on the builder, rather than on a builder of its own, if any
    args = [*(packages or []), *flags, "--dev", ident, "--arch", project.arch, "--local"]
    # all those built for the architecture by default
    keys = [] if options.get("--dry-run") else [*(packages or []), "--dev", ident, "--arch", project.arch]
    if keys:
        sign_builds(project, None, final=False)  # the developer's key, made here, for the builder to sign with it
    with project.exclusive():
        code, built = builders.build(project, host, args, keys, ident)
    if code:
        raise typer.Exit(code)
    if missing := sorted(name for name, key in built.items() if not cached_build(project, name, key).exists()):
        msg = f"the builds of {', '.join(missing)} did not come back from the builder"
        raise RuntimeError(msg)


def keys(
    packages: Packages = None,
    dev: Dev = None,
    arch: Arch = None,
    recipe: Annotated[bool, typer.Option("--recipe", help="Only the hash of the recipe, without the keys.")] = False,
) -> None:
    """Print, as JSON, the hash of the recipe of the builds, and the cache keys of the builds of the packages, all by
    default, with the development builds of --dev: for the builders, see xcraft.machines.builders. It changes nothing.
    """
    found: dict[str, object] = {"recipe": buildkey.recipe(unprepared_project(packages, arch=arch))}
    if not recipe:
        project = prepared_project(packages, arch=arch, readonly=True)  # what the builds lock, or refuse to
        cache_keys = dev_keys(project, dev)[0]
        found["keys"] = {name: cache_keys[name] for name in packages or sorted(project.packages)}
    sys.stdout.write(json.dumps(found) + "\n")


def build(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Packages to build, all by default.")] = None,
    no_deps: Annotated[
        bool, typer.Option("--no-deps", help="Build only the given packages, not what they need.")
    ] = False,
    with_dependents: Annotated[
        bool, typer.Option("--dependents", help="Also build the packages built against these ones.")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Only show what would be built.")] = False,
    ids: Annotated[
        bool,
        typer.Option(
            "--ids",
            help="Only update the build IDs in xcraft.builds, as building would, without building; with --locked, "
            "only check them.",
        ),
    ] = False,
    fetch: Annotated[
        scheduler.Fetch,
        typer.Option(
            help="Which builds missing here to download from the remote storage rather than build: all it has, only "
            "those the packages to build need, like CI, or none.",
        ),
    ] = "all",
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Show the build logs.")] = False,
    lint_dev: Annotated[
        bool,
        typer.Option(
            "--lint",
            help="Also lint the binary packages of the development builds, as those of the final builds are: see "
            "xcraft lint.",
        ),
    ] = False,
    locked: Locked = False,
    no_reuse: Annotated[
        bool,
        typer.Option(
            "--no-reuse",
            help="Give new build IDs to rebuilds identical to the builds of the main branch, rather than reusing the "
            "main branch's: for an architecture that lacks those builds, like one being added.",
        ),
    ] = False,
    dune_cache: Annotated[
        bool,
        typer.Option(
            "--dune-cache",
            help="Give the development builds the cache of dune, for a developer iterating on a package: faster, but "
            "never the same as the builds of the main branch, so never reusing them.",
        ),
    ] = False,
    dev: Dev = None,
    final: Final = False,
    nocheck: NoCheck = False,
    arch: Arch = None,
    key: Key = None,
    jobs: Jobs = None,
    local: Local = False,
    _maintenance: Maintenance = None,
) -> None:
    r"""Build the given packages, all by default, and what they need, in the build environment.

    The packages whose build ID is not the main branch's get development builds, unless --final, see --dev. The builds
    are signed by --key, or the default key: \[sign], or else the developer's, which xcraft makes for the development
    builds when there is none, but not for --final.

    rpmlint lints the specs of the packages to build first, and the binary packages of the final builds: its errors
    fail the final builds, and only show for the development builds.

    The builds of an architecture with a builder, see $XCRAFT_BUILDERS, are made on it, natively, from a copy of the
    checkout, and copied back, unless --local, which --final and --key need then.
    """
    ident = dev_ident(ctx, dev, final=final, nocheck=nocheck)
    if ids:
        _update_ids(packages, dry_run=dry_run, locked=locked, arch=arch)
        return
    if not local and (host := builders.builders().get((project := unprepared_project(packages, arch=arch)).arch)):
        options: dict[str, bool | str] = {"--no-deps": no_deps, "--dependents": with_dependents, "--dry-run": dry_run}
        options |= {
            "--verbose": verbose,
            "--lint": lint_dev,
            "--locked": locked,
            "--no-reuse": no_reuse,
            "--dune-cache": dune_cache,
            "--nocheck": nocheck,
            "--fetch": fetch,
            "--key": key or "",
            "--jobs": str(jobs or ""),
        }
        _build_remotely(project, host, packages, options, ident)
        return
    project = prepared_project(packages, locked=locked, arch=arch, readonly=dry_run)
    names = list(packages or sorted(project.packages))
    if with_dependents:
        names += sorted(dependents(project.deps, names) - set(names))
    if dry_run:
        buildid.update(project)  # in memory, or checked with --locked, like the builds
        plan = scheduler.planned(project, names, with_deps=not no_deps, dev=ident, nocheck=nocheck, fetch=fetch)
        _show_plan(project, plan)
        return
    sign_builds(project, key, final=ident is None)
    with project.exclusive():
        results, keys, autorev = scheduler.build(
            project,
            names,
            with_deps=not no_deps,
            verbose=verbose,
            dev=ident,
            nocheck=nocheck,
            fetch=fetch,
            lint_dev=lint_dev,
            reuse=not no_reuse,
            dune_cache=dune_cache,
            jobs=jobs,
        )
    if dev_built := [r.name for r in results if r.name in autorev and r.status == "built"]:
        if verbose:
            for name in dev_built:
                for rpm in sorted((cached_build(project, name, keys[name]) / "RPMS").rglob("*.rpm")):
                    console.print(str(rpm), markup=False)
        hint("", f"xcraft repo {' '.join(dev_built)}", " makes a repository of these development builds, for the hosts")
    counts = Counter(r.status for r in results)
    statuses = ("built", "reused", "fetched", "cached", "stored", "failed", "skipped")
    console.print(", ".join(f"{counts[status]} {status}" for status in statuses if counts[status]))
    if any(r.failed for r in results):
        raise typer.Exit(1)
