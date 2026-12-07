"""xcraft reproduce."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from xcraft.builds.reproduce import DIR
from xcraft.builds.reproduce import reproduce as reproduced
from xcraft.commands import (
    Arch,
    Dev,
    Final,
    Key,
    Local,
    Locked,
    Maintenance,
    NoCheck,
    dev_ident,
    package_argument,
    prepared_project,
    sign_builds,
    unprepared_project,
)
from xcraft.display import console
from xcraft.machines import builders

_SHOWN = 20
"""How many differences of a package are shown, the others counted."""


def reproduce(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Packages to build again, all by default.")] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Show the build logs.")] = False,
    locked: Locked = False,
    dev: Dev = None,
    final: Final = False,
    nocheck: NoCheck = False,
    with_caches: Annotated[
        bool,
        typer.Option(
            "--with-caches",
            help="Keep the compiler caches, the remote storage's fetched without one here, for a quick check of what "
            "they do not cache, like the links and the packaging: what they cache is the same by construction.",
        ),
    ] = False,
    times: Annotated[
        int,
        typer.Option(
            min=1,
            help="How many times to build each package again, until it differs: a difference may come only sometimes.",
        ),
    ] = 1,
    arch: Arch = None,
    key: Key = None,
    local: Local = False,
    _maintenance: Maintenance = None,
) -> None:
    """Build the given packages again, all by default, and check that they are the same as their builds: reproducible.

    Their builds must be ready, built or in the remote storage, like those of what they need, which are fetched: it
    fails otherwise, without building them, see xcraft build. Each one is built again alone, against the same builds of
    the packages it is built against, without its compiler caches, unless --with-caches, which fetches that of the
    remote storage when there is none, nor anything else fetched, with the same key and release, then compared with its
    build: the same packages, files, by their paths, digests, modes, owners, groups, flags and link targets, not their
    times, dependencies and scriptlets. Its build stays; the rebuild
    is dropped, or kept in .xcraft/reproduce/<package>/again when it differs, which fails. With --times, it is built
    again that many times, until a rebuild differs: some differences come only sometimes.

    On the builder of the architecture, if any, unless --local, like xcraft build, which --final and --key need then.
    """
    ident = dev_ident(ctx, dev, final=final, nocheck=nocheck)
    if not local and (host := builders.builders().get((project := unprepared_project(packages, arch=arch)).arch)):
        if ident is None or key:
            msg = "remote builders sign with the developer key only. Add --local to use --final or --key."
            raise typer.BadParameter(msg)
        flags = [*(["--verbose"] if verbose else []), *(["--locked"] if locked else [])]
        flags += [*(["--nocheck"] if nocheck else []), "--dev", ident]
        flags += [*(["--with-caches"] if with_caches else []), "--times", str(times)]
        code = builders.reproduce(project, host, [*(packages or []), *flags, "--arch", project.arch, "--local"], ident)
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
            console.print(f"[bold red]✗[/] {name}: rebuild differs from the original. See .xcraft/{DIR}/{name}/again.")
        else:  # its rebuild failed, or changed its key: nothing to compare
            console.print(f"[bold red]✗[/] {name}: could not compare the rebuild")
        for difference in differences[:_SHOWN]:
            console.print(f"  {escape(difference)}")
        if len(differences) > _SHOWN:
            console.print(f"  and {len(differences) - _SHOWN} more")
    same = sum(not d for d in found.values())
    console.print(f"{same} reproducible, {len(found) - same} failed to reproduce")
    if same < len(found):
        raise typer.Exit(1)
