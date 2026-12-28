"""xcraft push."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from xcraft import branches
from xcraft.buildenv import image_copy, upstream_copy
from xcraft.buildenv.resolution import push_resolutions
from xcraft.builds import ccache
from xcraft.commands import (
    VERSIONS,
    Arch,
    Key,
    To,
    complete_arch,
    package_argument,
    prepared_project,
    remote_storage,
    subcommand_defaults,
    unprepared_project,
)
from xcraft.display import activity, console
from xcraft.distribution.iso import push_isos
from xcraft.distribution.pushing import copy_packages, copy_to_private, push_builds, push_upstream
from xcraft.packaging.sources import push_sources, stored_sources
from xcraft.project import Project, Remote, StorageName
from xcraft.signing import key_signer
from xcraft.storage import pages

Final = Annotated[
    bool,
    typer.Option(
        "--final", rich_help_panel=VERSIONS, help="Include final builds for packages that have development versions."
    ),
]

app = typer.Typer(name="push", subcommand_metavar="[COMMAND] [ARGS]...")


def _push_upstream(project: Project, storage: Remote) -> list[str]:
    """Copy the pinned upstream packages the copy of `storage` misses, and return the problems: without holding the
    project exclusively, as it only reads the lock, and writes its own files.
    """
    problems = push_upstream(project, storage)
    for problem in problems:
        console.print(f"[red]✗[/] {escape(problem)}")
    return [f"Upstream copy incomplete. Problems found: {len(problems)}. See details above."] if problems else []


@app.callback(invoke_without_command=True)
def everything(
    ctx: typer.Context,
    final: Final = False,
    arch: Arch = None,
    key: Key = None,
    to: To = "dev",
    from_: Annotated[
        StorageName | None,
        typer.Option(
            "--from",
            help="Instead of the normal upload, copy missing sources and trusted final builds directly between "
            "buckets on the same S3 service. Use without a subcommand. Use this to release what a maintenance "
            "branch built privately. The destination must trust the signing key.",
        ),
    ] = None,
) -> None:
    """Upload missing sources, builds and dependency data to a remote.

    Without a subcommand, upload source archives for the selected architecture, eligible final builds and directory
    indexes, then dependency resolutions and pinned upstream packages. Use another architecture for packages
    excluded here. Use separate subcommands for ISOs and compiler caches.

    xcraft skips builds of packages with development versions unless you specify --final. If some inputs are
    missing, xcraft uploads the available items and reports the missing ones as an error.
    """
    if ctx.invoked_subcommand:
        subcommand_defaults(ctx)
        return
    project = prepared_project(arch=arch)
    if from_:
        source = remote_storage(project, from_, write=False)
        # the release of an embargo, to main only, see docs/embargo-design.md: the others refused on its branch
        storage = remote_storage(project, to, write=not (from_ == "private" and to == "main"))
        if missing := copy_packages(project, source, storage):
            msg = f"Missing from both {from_} and {to}: {', '.join(missing)}"
            raise RuntimeError(msg)
        return
    storage = remote_storage(project, to)
    copy_to_private(project, storage)
    # those of the packages of the architecture: the others' are not fetched here, nor needed
    absent = push_sources(project, storage, sorted(project.packages))
    signer = key_signer(project, key)
    not_built = push_builds(project, storage, None, signer=signer, final=final)
    push_resolutions(project, storage, signer=signer)
    copied = _push_upstream(project, storage)
    if problems := [
        *([f"Missing from the source cache: {', '.join(absent)}"] if absent else []),
        *([f"Packages without eligible builds: {', '.join(not_built)}"] if not_built else []),
        *copied,
    ]:
        raise RuntimeError("; ".join(problems))


@app.command()
def sources(
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Check availability without uploading. Exit 1 if any archives are missing."),
    ] = False,
    unfetchable: Annotated[
        bool,
        typer.Option(
            "--unfetchable",
            help="Only include archives unavailable from their spec URLs. xcraft tests the URLs by downloading the "
            "files. Private storage includes all archives.",
        ),
    ] = False,
    arch: Arch = None,
    to: Annotated[
        StorageName,
        typer.Option(
            "--to",
            help="Select a destination remote from xcraft.toml. Use auto for private on embargo branches and dev "
            "elsewhere.",
        ),
    ] = "dev",
) -> None:
    """Upload missing source archives to a remote."""
    project = unprepared_project(packages, arch=arch)
    if to == "auto":
        # dev when the history fetched cannot tell, which refuses to write then
        to = "private" if branches.embargoed(project) else "dev"
    if check:
        stored = stored_sources(project, remote_storage(project, to, write=False), packages, unfetchable=unfetchable)
        missing = [filename for (filename, _), here in stored.items() if not here]
        for filename in missing:
            console.print(f"[red]✗[/] {filename}: missing from remote storage")
        console.print(f"Source archives: {len(stored) - len(missing)} available remotely, {len(missing)} missing.")
        if missing:
            raise typer.Exit(1)
        return
    copy_to_private(project, storage := remote_storage(project, to), packages, builds=False)
    if missing := push_sources(project, storage, packages, unfetchable=unfetchable):
        msg = f"Missing from the source cache: {', '.join(missing)}"
        raise RuntimeError(msg)


@app.command()
def builds(
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    final: Final = False,
    arch: Arch = None,
    key: Key = None,
    to: To = "dev",
) -> None:
    """Upload current final builds to a remote.

    xcraft skips packages with development builds by default. This command never uploads development builds or
    builds made with --nocheck.
    """
    project = prepared_project(packages, arch=arch)
    storage, signer = remote_storage(project, to), key_signer(project, key)
    copy_to_private(project, storage, packages)
    if not_built := push_builds(project, storage, packages, signer=signer, final=final):
        msg = f"Packages without eligible builds: {', '.join(not_built)}"
        raise RuntimeError(msg)


@app.command()
def isos(arch: Arch = None, key: Key = None, to: To = "dev") -> None:
    """Upload cached full and netinstall ISOs for this checkout.

    This command does not build missing ISOs.
    """
    project = Project.find(arch)
    with project.exclusive():
        push_isos(project, remote_storage(project, to), signer=key_signer(project, key))


@app.command()
def resolutions(
    arch: Annotated[
        str | None,
        typer.Option(
            help="Select the architecture for project setup. xcraft uploads resolutions for all architectures "
            "regardless of --arch.",
            show_default=False,
            autocompletion=complete_arch,
        ),
    ] = None,
    key: Key = None,
    to: To = "dev",
) -> None:
    """Upload resolved image and build root dependencies.

    This covers all configured architectures so other checkouts can reuse the results.
    """
    project = prepared_project(arch=arch)
    push_resolutions(project, remote_storage(project, to), signer=key_signer(project, key))


@app.command("upstream")
def upstream_packages(
    rpms: Annotated[
        list[str] | None,
        typer.Argument(help="Paths or URLs of signed RPMs to add instead of copying the locked packages."),
    ] = None,
    arch: Arch = None,
    to: To = "dev",
) -> None:
    """Save upstream RPMs on a remote for future builds.

    By default, xcraft reads the existing lock without resolving it and copies missing pinned packages and source
    RPMs from local storage, the latest snapshot or upstream repositories. Builds, dependency resolution and
    publication can use these copies after upstream removes the originals.

    Specify RPMs to add older packages that upstream no longer serves. Each RPM must carry a valid repository
    signature. xcraft adds each RPM to the copy for --arch or to the source package copy. The lock can then pin it.
    """
    project = Project.find(arch)
    storage = remote_storage(project, to)
    if rpms:
        known = upstream_copy.add(project, storage, rpms)
        console.print(f"upstream copy: {len(rpms) - len(known)} added, {len(known)} there already")
    elif problems := _push_upstream(project, storage):
        raise RuntimeError("; ".join(problems))


@app.command("image")
def base_image(arch: Arch = None, to: To = "dev") -> None:
    """Copy the base container image from its registry to a remote.

    xcraft copies missing layers only. Builds can use this copy if the registry removes the image.
    """
    project = Project.find(arch)
    if image_copy.push_image(project, remote_storage(project, to)):
        console.print(f"[green]↑[/] the base image of {project.arch}")
    else:
        console.print(f"The base image for {project.arch} is already in remote storage.")


@app.command("ccache")
def caches(
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    arch: Arch = None,
    key: Key = None,
    to: To = "dev",
) -> None:
    """Upload compiler caches for the selected packages.

    This also updates directory indexes. Run it separately from xcraft push. Compiler caches can be large and change
    after each build.
    """
    project = prepared_project(packages, arch=arch)
    storage = remote_storage(project, to)
    pushed = [
        name
        for name in packages or sorted(project.packages)
        if ccache.push(project, storage, name, signer=key_signer(project, key))
    ]
    for name in pushed:
        console.print(f"[green]↑[/] {name}")
    if pushed:
        with activity("making the pages of the directories"):
            pages.update_pages(project, storage, [f"{ccache.remote_path(project, name)}/" for name in pushed])
    console.print(f"Compiler caches uploaded: {len(pushed)}")


@app.command()
def index(to: To = "dev") -> None:
    """Generate index.html listings for all remote directories."""
    project = Project.find()
    storage = remote_storage(project, to)
    with activity("making the pages of the directories"):
        count = pages.update_pages(project, storage, [""])
    console.print(f"Directory pages generated: {count}")
