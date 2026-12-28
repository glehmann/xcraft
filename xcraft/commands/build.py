"""xcraft build."""

from __future__ import annotations

import json
import shlex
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
        msg = "Specify a branch revision for --check-against, for example origin/master."
        raise typer.BadParameter(msg)
    if not ids:
        msg = "--check-against checks build IDs only. Add --ids."
        raise typer.BadParameter(msg)
    if packages or dry_run:
        msg = "--ids applies to all packages." if packages else "--ids already skips the build."
        if packages:
            msg += (
                f" Omit the package names: {', '.join(packages)}."
                if len(packages) > 1
                else f" Omit the package name {packages[0]}."
            )
        if dry_run:
            msg += " Omit --dry-run."
            if not locked and against is None:
                msg += " To check IDs without saving, use --ids --locked"
        raise typer.BadParameter(msg)
    project = prepared_project(locked=locked or against is not None, arch=arch)
    release.check_parsed(project.parsed, sorted(project.parsed))
    with project.exclusive():
        if against is not None:
            console.print(
                (
                    f"Build IDs are up to date. This checkout replaces {against} rather than descending from it. "
                    "Only maintainers may rewrite an official branch, and only for unpublished work."
                )
                if buildid.check_against(project, against)
                else f"Build IDs are up to date relative to {against}."
            )
            return
        if not scheduler.update_build_ids(project):
            console.print("Build IDs are up to date.")
        scheduler.warn_unchecked(project, dev)


def _lint(*, lint_fail: bool, no_lint: bool, final: bool) -> scheduler.Lint:
    """Return what rpmlint does for the development builds, with --lint, or --no-lint, which final builds refuse."""
    if no_lint and (lint_fail or final):
        msg = "Final builds always run rpmlint. Remove --no-lint." if final else "Choose either --lint or --no-lint."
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


def _build_remotely(project: Project, host: str, packages: list[str] | None, options: list[str], ident: str) -> None:
    """Build `packages` on the builder `host` with the `options` given, and check that their builds came back under the
    keys the builder gives: without preparing the project here, which a builder spares a slow machine.
    """
    # --local: on the builder, rather than on a builder of its own, if any
    args = [*(packages or []), *options, "--dev", ident, "--arch", project.arch, "--local"]
    # all those built for the architecture by default
    keys = [] if "--dry-run" in options else [*(packages or []), "--dev", ident, "--arch", project.arch]
    if keys:
        sign_builds(project, None, final=False)  # the developer's key, made here, for the builder to sign with it
    with project.exclusive():
        code, built = builders.build(project, host, args, keys, ident)
    if code:
        raise typer.Exit(code)
    if missing := sorted(name for name, key in built.items() if not cached_build(project, name, key).exists()):
        msg = f"The remote builder did not return these builds: {', '.join(missing)}"
        raise RuntimeError(msg)


def keys(
    packages: cli.Packages = None,
    dev: cli.Dev = None,
    arch: cli.Arch = None,
    recipe: Annotated[bool, typer.Option("--recipe", help="Print only the recipe hash.")] = False,
) -> None:
    """Print the build recipe hash and package cache keys as JSON.

    xcraft runs this read-only command on the builders to compare the recipes and find their builds.
    """
    found: dict[str, object] = {"recipe": buildkey.recipe(unprepared_project(packages, arch=arch))}
    if not recipe:
        project = prepared_project(packages, arch=arch, readonly=True)  # what the builds lock, or refuse to
        cache_keys = dev_keys(project, dev)[0]
        found["keys"] = {name: cache_keys[name] for name in packages or sorted(project.packages)}
    sys.stdout.write(json.dumps(found) + "\n")


def _repo_command(packages: list[str], arch: str | None, dev: str | None, key: str | None, *, nocheck: bool) -> str:
    args = ["xcraft", "repo", *packages]
    if arch:
        args.extend(["--arch", arch])
    if dev and dev != "dev":
        args.extend(["--dev", dev])
    if key:
        args.extend(["--key", key])
    if nocheck:
        args.append("--nocheck")
    return shlex.join(args)


def build(
    ctx: typer.Context,
    packages: Annotated[
        list[str] | None, package_argument("Packages to build. Defaults to all packages for this architecture.")
    ] = None,
    no_deps: Annotated[bool, typer.Option("--no-deps", help="Skip building dependencies.")] = False,
    with_dependents: cli.Dependents = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "-n", help="Show the build and fetch plan without building or fetching packages."),
    ] = False,
    ids: Annotated[
        bool,
        typer.Option(
            "--ids",
            help="Update build IDs in xcraft.builds for all packages without building them. Add --locked to check "
            "for changes without saving. Omit package names and --dry-run.",
        ),
    ] = False,
    check_against: Annotated[
        str | None,
        typer.Option(
            "--check-against",
            metavar="REV",
            help="With --ids, only check build IDs against the previous tip of an official branch, such as "
            "origin/master. Works even after a history rewrite.",
        ),
    ] = None,
    fetch: Annotated[
        scheduler.Fetch,
        typer.Option(
            help="For the builds missing here: download all the remote has (all), only the dependencies of the "
            "packages to build (needed), or none (none).",
        ),
    ] = "all",
    verbose: cli.Verbose = False,
    lint_fail: Annotated[
        bool,
        typer.Option(
            "--lint",
            help="Fail development builds on rpmlint errors.",
        ),
    ] = False,
    no_lint: Annotated[
        bool,
        typer.Option(
            "--no-lint",
            help="Skip rpmlint for development builds.",
        ),
    ] = False,
    locked: cli.Locked = False,
    no_reuse: Annotated[
        bool,
        typer.Option(
            "--no-reuse",
            help="Assign new build IDs even when rebuilds match the main branch. Useful when adding an architecture.",
        ),
    ] = False,
    dune_cache: Annotated[
        bool,
        typer.Option(
            "--dune-cache",
            help="Enable the Dune cache for development builds. This speeds up builds, but the results differ from "
            "those of the main branch, so xcraft can't reuse them.",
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
    """Build packages and their build dependencies.

    Omit package names to build all packages for the selected architecture. Use --dry-run to see which packages
    xcraft would build or fetch.

    Packages whose build IDs differ from the main branch get development versions by default. xcraft can create a
    developer key for these builds. By default, rpmlint checks specs before the build and binary RPMs afterwards.
    Lint errors are warnings for development builds unless you use --lint.

    Final builds always run %check and fail on rpmlint errors. With --final, you need an existing signing key.

    If a builder is configured for this architecture, xcraft copies the checkout there for native builds and brings
    the builds back. In that case, add --local to use --final or --key.
    """
    ident = cli.dev_ident(ctx, dev, final=final, nocheck=nocheck)
    lint = _lint(lint_fail=lint_fail, no_lint=no_lint, final=final)
    if ids or check_against is not None:
        _update_ids(packages, dry_run=dry_run, locked=locked, arch=arch, dev=ident, against=check_against, ids=ids)
        return
    if not local and (host := builders.builders().get(Project.find(arch).arch)):
        project = unprepared_project(packages, arch=arch)
        _build_remotely(project, host, packages, cli.forwarded(ctx), cli.builder_ident(ident, key))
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
        hint("To create a repository for test hosts, run ", _repo_command(dev_built, arch, ident, key, nocheck=nocheck))
    counts = Counter(r.status for r in results)
    statuses = ("built", "reused", "fetched", "cached", "stored", "failed", "skipped")
    console.print(", ".join(f"{counts[status]} {status}" for status in statuses if counts[status]))
    if any(r.failed for r in results):
        raise typer.Exit(1)
