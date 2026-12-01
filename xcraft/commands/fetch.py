"""xcraft fetch."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft.builds import ccache, scheduler
from xcraft.builds.cache import cache_keys, cached_build
from xcraft.builds.devbuilds import developed
from xcraft.commands import (
    Arch,
    Final,
    Maintenance,
    package_argument,
    prepared_project,
    subcommand_defaults,
    unprepared_project,
)
from xcraft.display import activity, console, transfers
from xcraft.packaging.sources import SourceError, fetch_sources
from xcraft.process import thread_pool
from xcraft.project import Project

app = typer.Typer(name="fetch", subcommand_metavar="[COMMAND] [ARGS]...")


@app.callback(invoke_without_command=True)
def everything(ctx: typer.Context, final: Final = False, arch: Arch = None, _maintenance: Maintenance = None) -> None:
    """Download what the caches do not have yet, from the main remote storage, or else the dev one, or else, on an
    embargo branch, the private one.

    Without a command: the current builds of all the packages, when there is a remote storage, then their sources. The
    packages with development builds are skipped, unless --final, which downloads their final builds, if any.
    """
    if ctx.invoked_subcommand:
        subcommand_defaults(ctx)
        return
    if Project.find(arch).config.remote:
        builds(final=final, arch=arch)
    sources(arch=arch)


@app.command()
def sources(
    packages: Annotated[
        list[str] | None, package_argument("Packages whose source archives to download, all by default.")
    ] = None,
    arch: Arch = None,
    _maintenance: Maintenance = None,
) -> None:
    """Download the source archives of the packages, all by default, missing from the source cache: from the remote
    storage, or else from the URL in the spec.
    """
    project = unprepared_project(packages, arch=arch)
    missing = {}
    for name in packages or sorted(project.package_dirs):
        try:  # the others too, when a download fails
            if archives := fetch_sources(project, name):
                missing[name] = (
                    f"{', '.join(archives)} found nowhere: not in the remote storage, nor at a URL of the spec"
                )
        except SourceError as e:
            missing[name] = str(e)
    for name, why in missing.items():
        console.print(f"[red]✗[/] {name}: {why}")
    if missing:
        raise typer.Exit(1)
    console.print("all the source archives are in the source cache")


@app.command("ccache")
def caches(
    packages: Annotated[
        list[str] | None, package_argument("Packages whose compiler caches to download, all by default.")
    ] = None,
    arch: Arch = None,
    _maintenance: Maintenance = None,
) -> None:
    """Add to the local compiler caches of the given packages, all by default, the entries of the remote storage.

    They are not downloaded by xcraft fetch without a command, but a build gets the one of its package when it has
    none.
    """
    project = unprepared_project(packages, arch=arch)
    if not project.config.remote:
        msg = "no remote storage: see [remote.main] and [remote.dev] in xcraft.toml"
        raise typer.BadParameter(msg)
    fetched = [name for name in packages or sorted(project.package_dirs) if ccache.fetch(project, name)]
    for name in fetched:
        console.print(f"[green]↓[/] {name}")
    console.print(f"{len(fetched)} fetched")


@app.command()
def builds(
    packages: Annotated[
        list[str] | None, package_argument("Packages whose builds to download, all by default.")
    ] = None,
    final: Final = False,
    arch: Arch = None,
    _maintenance: Maintenance = None,
) -> None:
    """Download from the remote storage the current builds of the packages, all by default, missing from the cache.

    The packages with development builds are skipped, unless --final, which downloads their final builds, if any.
    Those the remote storage does not have are counted, without failing.
    """
    project = prepared_project(packages, arch=arch)
    if not project.config.remote:
        msg = "no remote storage: see [remote.main] and [remote.dev] in xcraft.toml"
        raise typer.BadParameter(msg)
    keys, skipped = cache_keys(project), set() if final else developed(project)
    if shown := sorted(skipped & {*(packages or project.packages)}):
        console.print(f"development builds, not fetched: {', '.join(shown)}")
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
        transfers(f"Fetching {len(sizes)} builds", sum(sizes.values()), scheduler.FETCHES) as transfer,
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
    console.print(f"{len(fetched)} fetched, {len(cached)} already cached, {len(absent)} not in the remote storage")
