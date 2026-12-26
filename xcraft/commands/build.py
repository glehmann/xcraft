"""xcraft build."""

from __future__ import annotations

import json
import sys
from collections import Counter
from typing import Annotated

import typer

from xcraft import commands as cli
from xcraft.buildenv.graph import dependents
from xcraft.builds import buildid, buildkey, scheduler
from xcraft.builds.cache import cached_build, previous_duration
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import package_argument, prepared_project, sign_builds, unprepared_project
from xcraft.display import console, duration, hint
from xcraft.machines import builders
from xcraft.packaging import release
from xcraft.project import Project


def _update_ids(
    packages: list[str] | None,
    *,
    dry_run: bool,
    locked: bool,
    arch: str | None,
    dev: str | None,
    against: str | None,
    ids: bool,
) -> None:
    """Update the build IDs of all the packages, for xcraft build --ids, or check them with `locked`, then warn about
    the dependencies the lock of the builds cannot check, with the builds of `dev` too, see scheduler.warn_unchecked().
    Fail when a spec cannot be parsed: its package would be numbered with the release recorded before.
    With `against`, only check them going to the official branch at that commit, see buildid.check_against().
    """
    if against is not None and not against.strip():
        msg = "--check-against needs the commit of the branch, like origin/master."
        raise typer.BadParameter(msg)
    if not ids:
        msg = "--check-against only checks the build IDs. Add --ids."
        raise typer.BadParameter(msg)
    if packages or dry_run:
        msg = "--ids updates build IDs for all packages. Remove the package arguments and --dry-run."
        raise typer.BadParameter(msg)
    project = prepared_project(locked=locked or against is not None, arch=arch)
    release.check_parsed(project.parsed, sorted(project.parsed))
    with project.exclusive():
        if against is not None:
            console.print(
                f"the build IDs are up to date after {against}, which they rewrite. Only the maintainers rewrite an "
                "official branch, and only work never published"
                if buildid.check_against(project, against)
                else f"the build IDs are up to date after {against}"
            )
            return
        if not scheduler.update_build_ids(project):
            console.print("the build IDs are up to date")
        scheduler.warn_unchecked(project, dev)


def _lint(*, lint_fail: bool, no_lint: bool, final: bool) -> scheduler.Lint:
    """Return what rpmlint does for the development builds, with --lint, or --no-lint, which final builds refuse."""
    if no_lint and (lint_fail or final):
        msg = "--no-lint skips the lint of development builds only. Remove --lint and --final."
        raise typer.BadParameter(msg)
    return "fail" if lint_fail else "off" if no_lint else "warn"


def _show_plan(project: Project, plan: scheduler.Plan) -> None:
    """Show what `plan` builds or fetches, how long it took last time, and how many are cached or stored."""
    estimates = {name: previous_duration(project, name) for name in plan.to_build}
    for name in plan.order:
        if name in estimates:
            estimate = f" [dim](~{duration(d)})[/]" if (d := estimates[name]) else ""
            console.print(f"[bold]build[/]    {name}{estimate}")
        elif name in plan.fetched:
            console.print(f"[dim]fetch[/]    {name}")
    summary = [f"{len(plan.to_build)} to build"]
    if durations := list(filter(None, estimates.values())):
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
    project: Project, host: str, packages: list[str] | None, options: dict[str, bool | str], ident: str
) -> None:
    """Build `packages` on the builder `host` with the `options` given, and check that their builds came back under the
    keys the builder gives: without preparing the project here, which a builder spares a slow machine.
    """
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
        msg = f"the remote builder did not return these builds: {', '.join(missing)}"
        raise RuntimeError(msg)


def keys(
    packages: cli.Packages = None,
    dev: cli.Dev = None,
    arch: cli.Arch = None,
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
    with_dependents: cli.Dependents = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Only show what would be built.")] = False,
    ids: Annotated[
        bool,
        typer.Option(
            "--ids",
            help="Only update the build IDs in xcraft.builds, as building would, without building; with --locked, "
            "only check them.",
        ),
    ] = False,
    check_against: Annotated[
        str | None,
        typer.Option(
            "--check-against",
            metavar="REV",
            help="With --ids, only check the build IDs going to the official branch at REV, like origin/master: as "
            "--locked does after a push from it, even for an exceptional rewrite, which doesn't descend from it.",
        ),
    ] = None,
    fetch: Annotated[
        scheduler.Fetch,
        typer.Option(
            help="Which builds missing here to download from the remote storage rather than build: all it has, only "
            "those the packages to build need, like CI, or none.",
        ),
    ] = "all",
    verbose: cli.Verbose = False,
    lint_fail: Annotated[
        bool,
        typer.Option(
            "--lint",
            help="Fail the development builds on the errors of rpmlint, as the final builds do, rather than only "
            "showing them: see xcraft lint.",
        ),
    ] = False,
    no_lint: Annotated[
        bool,
        typer.Option(
            "--no-lint",
            help="Do not lint the development builds, to build faster while iterating: the final builds always are.",
        ),
    ] = False,
    locked: cli.Locked = False,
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
    dev: cli.Dev = None,
    final: cli.Final = False,
    nocheck: cli.NoCheck = False,
    arch: cli.Arch = None,
    key: cli.Key = None,
    jobs: cli.Jobs = None,
    local: cli.Local = False,
) -> None:
    r"""Build the given packages, all by default, and what they need, in the build environment.

    The packages whose build ID is not the main branch's get development builds, unless --final, see --dev. The builds
    are signed by --key, or the default key: \[sign], or else the developer's, which xcraft makes for the development
    builds when there is none, but not for --final.

    rpmlint lints the specs of the packages to build first, and their binary packages: its errors fail the final
    builds, and only show for the development builds, unless --lint, or --no-lint, which skips it.

    The builds of an architecture with a builder, see $XCRAFT_BUILDERS, are made on it, natively, from a copy of the
    checkout, and copied back, unless --local, which --final and --key need then.
    """
    ident = cli.dev_ident(ctx, dev, final=final, nocheck=nocheck)
    lint = _lint(lint_fail=lint_fail, no_lint=no_lint, final=final)
    if ids or check_against is not None:
        _update_ids(packages, dry_run=dry_run, locked=locked, arch=arch, dev=ident, against=check_against, ids=ids)
        return
    if not local and (host := builders.builders().get(Project.find(arch).arch)):
        options: dict[str, bool | str] = {"--no-deps": no_deps, "--dependents": with_dependents, "--dry-run": dry_run}
        options |= {
            "--verbose": verbose,
            "--lint": lint_fail,
            "--no-lint": no_lint,
            "--locked": locked,
            "--no-reuse": no_reuse,
            "--dune-cache": dune_cache,
            "--nocheck": nocheck,
            "--fetch": fetch,
            "--jobs": str(jobs or ""),
        }
        project = unprepared_project(packages, arch=arch)
        _build_remotely(project, host, packages, options, cli.builder_ident(ident, key))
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
            lint=lint,
            reuse=not no_reuse,
            dune_cache=dune_cache,
            jobs=jobs,
        )
    if dev_built := [r.name for r in results if r.name in autorev and r.status == "built"]:
        if verbose:
            for name in dev_built:
                for rpm in sorted((cached_build(project, name, keys[name]) / "RPMS").rglob("*.rpm")):
                    console.print(str(rpm), markup=False)
        hint("create a repository for test hosts with ", f"xcraft repo {' '.join(dev_built)}")
    counts = Counter(r.status for r in results)
    statuses = ("built", "reused", "fetched", "cached", "stored", "failed", "skipped")
    console.print(", ".join(f"{counts[status]} {status}" for status in statuses if counts[status]))
    if any(r.failed for r in results):
        raise typer.Exit(1)
