"""xcraft fetch."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft.builds import ccache, scheduler
from xcraft.builds.cache import cache_keys, cached_build
from xcraft.builds.devbuilds import developed
from xcraft.commands import (
    VERSIONS,
    Arch,
    package_argument,
    prepared_project,
    subcommand_defaults,
    unprepared_project,
)
from xcraft.display import activity, console, transfers
from xcraft.packaging.sources import SourceError, fetch_sources
from xcraft.process import thread_pool
from xcraft.project import Project

Final = Annotated[
    bool,
    typer.Option(
        "--final", rich_help_panel=VERSIONS, help="Fetch final builds even for packages with development versions."
    ),
]

app = typer.Typer(name="fetch", subcommand_metavar="[COMMAND] [ARGS]...")


@app.callback(invoke_without_command=True)
def everything(ctx: typer.Context, final: Final = False, arch: Arch = None) -> None:
    """Download missing builds and source archives into local caches.

    Without a subcommand, fetch current builds when a remote is configured, then fetch sources. xcraft skips builds
    of packages with development versions unless you specify --final. Use xcraft fetch ccache separately for
    compiler caches.

    xcraft checks main, then dev. On embargo branches it also checks private if needed.
    """
    if ctx.invoked_subcommand:
        subcommand_defaults(ctx)
        return
    if Project.find(arch).config.remote:
        builds(final=final, arch=arch)
    sources(arch=arch)


@app.command()
def sources(
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    arch: Arch = None,
) -> None:
    """Download missing source archives into the local cache.

    xcraft tries remote storage first, then the URLs in the spec.
    """
    project = unprepared_project(packages, arch=arch)
    missing = {}
    for name in packages or sorted(project.package_dirs):
        try:  # the others too, when a download fails
            if archives := fetch_sources(project, name):
                missing[name] = (
                    f"Could not find these archives in remote storage or at the URLs in the spec: {', '.join(archives)}"
                )
        except SourceError as e:
            missing[name] = str(e)
    for name, why in missing.items():
        console.print(f"[red]✗[/] {name}: {why}")
    if missing:
        raise typer.Exit(1)
    console.print("All requested source archives are in the local cache.")


@app.command("ccache")
def caches(
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    arch: Arch = None,
) -> None:
    """Merge remote compiler cache entries into local caches.

    Run this separately from xcraft fetch. A build also tries to fetch its compiler cache when none exists locally.
    """
    project = unprepared_project(packages, arch=arch)
    if not project.config.remote:
        msg = "No remote storage configured. Check [remote.main] and [remote.dev] in xcraft.toml."
        raise typer.BadParameter(msg)
    fetched = [name for name in packages or sorted(project.package_dirs) if ccache.fetch(project, name)]
    for name in fetched:
        console.print(f"[green]↓[/] {name}")
    console.print(f"Compiler caches fetched: {len(fetched)}")


@app.command()
def builds(
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    final: Final = False,
    arch: Arch = None,
) -> None:
    """Download current builds missing from the local cache.

    xcraft skips packages with development builds by default. It counts builds missing from remote storage without
    failing the command.
    """
    project = prepared_project(packages, arch=arch)
    if not project.config.remote:
        msg = "No remote storage configured. Check [remote.main] and [remote.dev] in xcraft.toml."
        raise typer.BadParameter(msg)
    keys, skipped = cache_keys(project), set() if final else developed(project)
    if shown := sorted(skipped & {*(packages or project.packages)}):
        console.print(f"Skipped packages with development builds: {', '.join(shown)}")
    names = [name for name in packages or sorted(project.packages) if name not in skipped]
    cached = [name for name in names if cached_build(project, name, keys[name]).exists()]
    with activity("reading the manifests of the builds"):
        sizes = {
            name: size
            for name in names
            if name not in cached and (size := scheduler.build_size(project, name, keys[name])) is not None
        }
    fetched, absent = [], [name for name in names if name not in cached and name not in sizes]
    with (
        transfers(f"Fetching {len(sizes)} builds", sum(sizes.values())) as transfer,
        thread_pool(scheduler.FETCHES) as pool,
    ):
        for name, found in zip(
            sizes, pool.map(lambda n: scheduler.fetch_build(project, n, keys[n], transfer=transfer), sizes), strict=True
        ):
            if found:
                fetched.append(name)
                console.print(f"[green]↓[/] {name}")
            else:
                absent.append(name)
    console.print(f"Builds: {len(fetched)} fetched, {len(cached)} already cached, {len(absent)} unavailable remotely.")
