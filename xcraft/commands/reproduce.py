"""xcraft reproduce."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from xcraft import commands as cli
from xcraft.builds.reproduce import DIR
from xcraft.builds.reproduce import reproduce as reproduced
from xcraft.commands import package_argument, prepared_project, sign_builds, unprepared_project
from xcraft.display import console
from xcraft.machines import builders
from xcraft.project import Project

_SHOWN = 20
"""How many differences of a package are shown, the others counted."""


def reproduce(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    verbose: cli.Verbose = False,
    locked: cli.Locked = False,
    dev: cli.Dev = None,
    final: cli.Final = False,
    nocheck: cli.NoCheck = False,
    with_caches: Annotated[
        bool,
        typer.Option(
            "--with-caches",
            help="Use compiler caches, fetching missing caches when available. Use for a quick check of linking "
            "and packaging. What the caches provide isn't checked.",
        ),
    ] = False,
    times: Annotated[
        int,
        typer.Option(
            min=1,
            help="Rebuild each package up to this many times. Stop at the first mismatch for that package. Some "
            "differences appear only occasionally.",
        ),
    ] = 1,
    arch: cli.Arch = None,
    key: cli.Key = None,
    local: cli.Local = False,
) -> None:
    """Rebuild packages and compare them with the originals.

    The original builds and their dependencies must be cached or available from a remote. Run xcraft build first if
    any are missing. Rebuilds skip compiler caches by default.

    xcraft rebuilds each package separately with the same dependencies, build key and release. It compares the RPMs,
    file paths, digests, modes, owners, groups, flags, links, dependencies and scriptlets. It ignores file
    timestamps.

    xcraft keeps the original build and discards matching rebuilds. On a mismatch, it exits with an error and saves
    the rebuild in .xcraft/reproduce/<package>/again.

    By default, xcraft uses the configured builder for the architecture, if any. In that case, add --local to use
    --final or --key.
    """
    ident = cli.dev_ident(ctx, dev, final=final, nocheck=nocheck)
    if not local and (host := builders.builders().get(Project.find(arch).arch)):
        project = unprepared_project(packages, arch=arch)
        ident = cli.builder_ident(ident, key)
        args = [*(packages or []), *cli.forwarded(ctx), "--dev", ident, "--arch", project.arch, "--local"]
        code = builders.reproduce(project, host, args, ident)
        raise typer.Exit(code)
    project = prepared_project(packages, locked=locked, arch=arch)
    sign_builds(project, key, final=ident is None)
    with project.exclusive():
        found = reproduced(
            project,
            list(packages or sorted(project.packages)),
            dev=ident,
            nocheck=nocheck,
            verbose=verbose,
            with_caches=with_caches,
            times=times,
        )
    for name, differences in found.items():
        if not differences:
            matched = f"all {times} rebuilds matched" if times > 1 else "rebuild matched"
            console.print(f"[bold green]✓[/] {name}: {matched} the original")
            continue
        if (project.state / DIR / name / "again").exists():
            console.print(f"[bold red]✗[/] {name}: rebuild differs from the original. See .xcraft/{DIR}/{name}/again")
        else:  # its rebuild failed, or changed its key: nothing to compare
            console.print(f"[bold red]✗[/] {name}: could not compare the rebuild with the original")
        for difference in differences[:_SHOWN]:
            console.print(f"  {escape(difference)}")
        if len(differences) > _SHOWN:
            console.print(f"  and {len(differences) - _SHOWN} more")
    same = sum(not d for d in found.values())
    console.print(f"Packages: {same} reproducible, {len(found) - same} failed to reproduce.")
    if same < len(found):
        raise typer.Exit(1)
