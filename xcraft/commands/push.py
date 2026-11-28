"""xcraft push."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from xcraft.buildenv import upstream_copy
from xcraft.buildenv.resolution import push_resolutions
from xcraft.builds import ccache
from xcraft.commands import Arch, Final, Key, Packages, To, prepared_project, remote_storage, unprepared_project
from xcraft.display import activity, console
from xcraft.distribution.iso import push_isos
from xcraft.distribution.pushing import copy_packages, push_builds, push_upstream
from xcraft.packaging.sources import push_sources, stored_sources
from xcraft.project import Project, Remote, StorageName
from xcraft.signing import key_signer
from xcraft.storage import pages

app = typer.Typer()


def _copy_to_private(
    project: Project, to: StorageName, packages: list[str] | None = None, *, builds: bool = True
) -> None:
    """Copy to the private bucket, `to`, what the main one has of `packages`, all by default, which it does not: the
    sources and builds of the release an embargo branch starts from, for it to have all those of its checkout, like the
    others, rather than only those of the packages the branch changed. The sources only without `builds`, see
    pushing.copy_packages().
    """
    if to == "private" and (main := project.config.remote.get("main")):
        copy_packages(project, main, remote_storage(project, to), packages, builds=builds)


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
            help="Copy from this bucket instead, server-side, the source archives and the final builds of the "
            "checkout the other one misses: those of a maintenance branch, made in private, for their release.",
        ),
    ] = None,
) -> None:
    """Upload to the remote storage what it does not have yet.

    Without a command: the sources and the builds of all the packages, but the development ones, unless --final, which
    uploads their final builds, with the pages of the directories of what is pushed: xcraft push index makes them all;
    the resolutions of the project, see xcraft push resolutions; then the pinned upstream packages, see xcraft push
    upstream.
    The sources are those of the packages of the architecture, not of those their specs exclude, which another
    architecture pushes. Those not in the source cache, like those of the packages which did not build, the packages
    not built, and the upstream ones found nowhere, do not keep the others from being pushed, then fail it.
    """
    if ctx.invoked_subcommand:
        if from_:
            msg = "copies all that is missing, not with a command"
            raise typer.BadParameter(msg, param_hint="--from")
        # all the options given before the subcommand are its defaults: those given after it win
        params = {k: v for k, v in ctx.params.items() if v is not None}
        ctx.default_map = {ctx.invoked_subcommand: params}
        return
    project = prepared_project(arch=arch)
    if from_:
        copy_packages(
            project, remote_storage(project, from_, write=False), remote_storage(project, to, write=from_ != "private")
        )
        return
    storage = remote_storage(project, to)
    _copy_to_private(project, to)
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
    packages: Packages = None,
    check: Annotated[
        bool, typer.Option("--check", help="Only fail when the selected bucket misses archives, for CI.")
    ] = False,
    arch: Arch = None,
    to: To = "dev",
) -> None:
    """Upload cached sources to the selected bucket, or only check it with --check."""
    project = unprepared_project(packages, arch=arch)
    if check:
        stored = stored_sources(project, remote_storage(project, to, write=False), packages)
        missing = [filename for (filename, _), here in stored.items() if not here]
        for filename in missing:
            console.print(f"[red]✗[/] {filename} is not in the remote storage")
        console.print(f"{len(stored) - len(missing)} archives in the remote storage, {len(missing)} missing")
        if missing:
            raise typer.Exit(1)
        return
    _copy_to_private(project, to, packages, builds=False)
    if missing := push_sources(project, remote_storage(project, to), packages):
        msg = f"not in the source cache: {', '.join(missing)}"
        raise RuntimeError(msg)


@app.command()
def builds(packages: Packages = None, final: Final = False, arch: Arch = None, key: Key = None, to: To = "dev") -> None:
    """Upload the current builds of the given packages, all by default.

    Development builds are never uploaded: the packages with ones are skipped, unless --final, which uploads their
    final builds.
    """
    project = prepared_project(packages, arch=arch)
    storage, signer = remote_storage(project, to), key_signer(project, key)
    _copy_to_private(project, to, packages)
    if not_built := push_builds(project, storage, packages, signer=signer, final=final):
        msg = f"not built: {', '.join(not_built)}"
        raise RuntimeError(msg)


@app.command()
def isos(arch: Arch = None, key: Key = None, to: To = "dev") -> None:
    """Upload cached full and netinstall ISOs matching the checkout, without building them."""
    project = Project.find(arch)
    with project.exclusive():
        push_isos(project, remote_storage(project, to), signer=key_signer(project, key))


@app.command()
def resolutions(arch: Arch = None, key: Key = None, to: To = "dev") -> None:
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


@app.command("ccache")
def caches(packages: Packages = None, arch: Arch = None, key: Key = None, to: To = "dev") -> None:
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
def index(to: To = "dev") -> None:
    """Make the index.html pages of all the directories of the remote storage, which does not list them."""
    project = Project.find()
    storage = remote_storage(project, to)
    with activity("making the pages of the directories"):
        count = pages.update_pages(project, storage, [""])
    console.print(f"{count} pages")
