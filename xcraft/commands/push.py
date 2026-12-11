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
    Arch,
    Final,
    Key,
    Maintenance,
    To,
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

app = typer.Typer(name="push", subcommand_metavar="[COMMAND] [ARGS]...")


def _push_upstream(project: Project, storage: Remote) -> list[str]:
    """Copy the pinned upstream packages the upstream copy of `storage` misses, and return the problems: without holding
    the project exclusively, like during a build, as it only reads the lock, and writes its own files.
    """
    problems = push_upstream(project, storage)
    for problem in problems:
        console.print(f"[red]✗[/] {escape(problem)}")
    return [f"the upstream copy is incomplete: {len(problems)} problems, see above"] if problems else []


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
            help="Copy from this remote storage instead, server-side, the source archives and the final builds of the "
            "checkout the other one misses: those of a maintenance branch, made in private, for their release. Not "
            "with a command. Both are buckets of the same S3 service.",
        ),
    ] = None,
    _maintenance: Maintenance = None,
) -> None:
    """Upload to the remote storage what it does not have yet.

    Without a command, it uploads the source archives and builds of all the packages, with the index pages of their
    directories, then the resolutions and the pinned upstream packages. The packages with development builds are
    skipped, unless --final, which uploads their final builds.

    The source archives are those of the packages of the architecture: another one pushes those its specs exclude here.
    What is missing, like a failed build or an upstream package found nowhere, doesn't keep the rest from being
    uploaded, but fails the command.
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
            msg = f"in neither the {from_} nor the {to} remote storage: {', '.join(missing)}"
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
        *([f"not in the source cache: {', '.join(absent)}"] if absent else []),
        *([f"not built: {', '.join(not_built)}"] if not_built else []),
        *copied,
    ]:
        raise RuntimeError("; ".join(problems))


@app.command()
def sources(
    packages: Annotated[
        list[str] | None, package_argument("Packages whose source archives to upload, all by default.")
    ] = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Only check that the remote storage has them all, failing otherwise, for CI."),
    ] = False,
    unfetchable: Annotated[
        bool,
        typer.Option(
            "--unfetchable",
            help="Only the archives no URL of their spec serves, which the builds could not download: the others are "
            "downloaded, which checks their URLs. All of them to the private remote storage, as an embargo may use "
            "URLs not public yet.",
        ),
    ] = False,
    arch: Arch = None,
    to: Annotated[
        StorageName,
        typer.Option(
            "--to",
            help="Remote storage, by its name in xcraft.toml, \\[remote.<name>], or auto: the private one on an embargo"
            " branch, dev otherwise.",
        ),
    ] = "dev",
    _maintenance: Maintenance = None,
) -> None:
    """Upload the source archives of the packages, all by default, that the remote storage misses, or only check it with
    --check.
    """
    project = unprepared_project(packages, arch=arch)
    if to == "auto":
        # dev when the history fetched cannot tell, which refuses to write then
        to = "private" if branches.embargoed(project) else "dev"
    if check:
        stored = stored_sources(project, remote_storage(project, to, write=False), packages, unfetchable=unfetchable)
        missing = [filename for (filename, _), here in stored.items() if not here]
        for filename in missing:
            console.print(f"[red]✗[/] {filename} is not in the remote storage")
        console.print(f"{len(stored) - len(missing)} archives in the remote storage, {len(missing)} missing")
        if missing:
            raise typer.Exit(1)
        return
    copy_to_private(project, storage := remote_storage(project, to), packages, builds=False)
    if missing := push_sources(project, storage, packages, unfetchable=unfetchable):
        msg = f"not in the source cache: {', '.join(missing)}"
        raise RuntimeError(msg)


@app.command()
def builds(
    packages: Annotated[list[str] | None, package_argument("Packages whose builds to upload, all by default.")] = None,
    final: Final = False,
    arch: Arch = None,
    key: Key = None,
    to: To = "dev",
    _maintenance: Maintenance = None,
) -> None:
    """Upload the current builds of the given packages, all by default.

    Development builds are never uploaded: the packages with ones are skipped, unless --final, which uploads their
    final builds.
    """
    project = prepared_project(packages, arch=arch)
    storage, signer = remote_storage(project, to), key_signer(project, key)
    copy_to_private(project, storage, packages)
    if not_built := push_builds(project, storage, packages, signer=signer, final=final):
        msg = f"not built: {', '.join(not_built)}"
        raise RuntimeError(msg)


@app.command()
def isos(arch: Arch = None, key: Key = None, to: To = "dev", _maintenance: Maintenance = None) -> None:
    """Upload cached full and netinstall ISOs matching the checkout, without building them."""
    project = Project.find(arch)
    with project.exclusive():
        push_isos(project, remote_storage(project, to), signer=key_signer(project, key))


@app.command()
def resolutions(arch: Arch = None, key: Key = None, to: To = "dev", _maintenance: Maintenance = None) -> None:
    """Upload the resolutions of the project as it is: the images and the build roots of all the architectures, which
    the commands fetch rather than resolving them, like in a new checkout.
    """
    project = prepared_project(arch=arch)
    push_resolutions(project, remote_storage(project, to), signer=key_signer(project, key))


@app.command("upstream")
def upstream_packages(
    rpms: Annotated[
        list[str] | None, typer.Argument(help="RPMs to add instead, by URL or path, like those of a vault.")
    ] = None,
    arch: Arch = None,
    to: To = "dev",
    _maintenance: Maintenance = None,
) -> None:
    """Copy to the upstream copy of the remote storage the pinned upstream packages it misses, and their source
    packages: from the store of the pinned RPMs of this machine, the latest snapshot, or else their repositories.

    The builds, the resolution and publishing take them from there once their repositories drop them. The lock is
    read as it is, not prepared: its pins may be resolved from that copy only.

    With RPMs, they are added instead, to the copy of the architecture, or of the source packages: versions their
    repositories dropped before any copy, which the lock can then pin. They must be signed with the keys of the
    repositories, like the pinned ones.
    """
    project = Project.find(arch)
    storage = remote_storage(project, to)
    if rpms:
        known = upstream_copy.add(project, storage, rpms)
        console.print(f"upstream copy: {len(rpms) - len(known)} added, {len(known)} there already")
    elif problems := _push_upstream(project, storage):
        raise RuntimeError("; ".join(problems))


@app.command("image")
def base_image(arch: Arch = None, to: To = "dev", _maintenance: Maintenance = None) -> None:
    """Copy the base image of the architecture to the remote storage, from its registry, as the registry serves it:
    the builds pull it from there once the registry drops it. Only what the storage misses is copied, the layers
    shared with another image being stored once.
    """
    project = Project.find(arch)
    if image_copy.push_image(project, remote_storage(project, to)):
        console.print(f"[green]↑[/] the base image of {project.arch}")
    else:
        console.print(f"the base image of {project.arch} is in the remote storage already")


@app.command("ccache")
def caches(
    packages: Annotated[
        list[str] | None, package_argument("Packages whose compiler caches to upload, all by default.")
    ] = None,
    arch: Arch = None,
    key: Key = None,
    to: To = "dev",
    _maintenance: Maintenance = None,
) -> None:
    """Update the compiler caches of the remote storage with those of the given packages, all by default, for CI, with
    the pages of their directories.

    They are not uploaded by xcraft push without a command: they are large, and change with each build.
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
    console.print(f"{len(pushed)} pushed")


@app.command()
def index(to: To = "dev", _maintenance: Maintenance = None) -> None:
    """Make the index.html pages of all the directories of the remote storage, which does not list them."""
    project = Project.find()
    storage = remote_storage(project, to)
    with activity("making the pages of the directories"):
        count = pages.update_pages(project, storage, [""])
    console.print(f"{count} pages")
