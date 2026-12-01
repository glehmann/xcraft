"""xcraft verify."""

from __future__ import annotations

import re
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.commands import Maintenance, remote_storage, unprepared_project
from xcraft.display import activity, console, transfers
from xcraft.distribution import verify as verifier
from xcraft.project import StorageName
from xcraft.storage import remote as remotes


def verify(
    paths: Annotated[
        list[str] | None,
        typer.Argument(
            help="Only check what is under these paths of the remote storage, like .xcraft/isos/aarch64/. "
            "Needs --remote.",
            metavar="PATH",
            show_default=False,
        ),
    ] = None,
    remote: Annotated[
        StorageName | None,
        typer.Option(
            "--remote",
            metavar="NAME",
            help="Check this remote storage, named as in xcraft.toml, instead of the local caches.",
        ),
    ] = None,
    published: Annotated[
        bool,
        typer.Option(
            "--published",
            help="Also check the published repositories and ISOs, under repos/ and isos/. They are mostly copies of "
            "what is checked anyway, so this mainly finds broken files that only a publication writes, like the "
            "repository metadata. Slow: everything published is downloaded.",
        ),
    ] = False,
    fix: Annotated[
        bool,
        typer.Option(
            "--fix",
            help="Repair what is broken. In a remote storage: upload the files again from the local caches if they "
            "have identical copies, which also repairs their published copies; otherwise, once one is confirmed lost "
            "through S3, delete the whole source archive, build or ISO, so that the next push uploads it again, but of "
            "a compiler cache, only the entries lost. The published repositories and ISOs are checked, not repaired. "
            "In the local caches: delete what is broken, so that it is built or downloaded again.",
        ),
    ] = False,
    delete_unreadable: Annotated[
        bool,
        typer.Option(
            "--delete-unreadable",
            help="With --fix, also delete from the remote storage what it fails to give while it answers about it, "
            "like when it lost a part of it, but also while one of its nodes is down: once sure that none is.",
        ),
    ] = False,
    _maintenance: Maintenance = None,
) -> None:
    """Check that the files xcraft stored are intact: the local caches, or a remote storage with --remote.

    In a remote storage, every source archive, build, ISO and other file xcraft uploaded is downloaded and compared
    with the checksum recorded for it: in the name of a source archive, or in the signed manifest of the directory of
    the other files. This finds the files the storage lost or altered, like after its disk filled up. Listing the
    storage needs its credentials, see xcraft login.

    In the local caches, the source archives, the ISOs and the RPMs of the builds are checked the same way.

    It fails when something is broken, unless --fix repairs it.
    """
    project = unprepared_project()
    if (paths and remote is None) or (delete_unreadable and not (fix and remote)):
        msg = "the paths need --remote, and --delete-unreadable both --remote and --fix"
        raise typer.BadParameter(msg)
    if remote is None:
        with activity("checking the caches"):
            problems = verifier.cache_problems(project)
        storage = None
    else:
        storage = remotes.trusting(project, remote, remote_storage(project, remote, write=fix))
        with activity(f"reading the manifests of {remote}") as on_line:
            planned = verifier.plan(project, storage, published=published, under=paths, on_line=on_line)
        with transfers(f"Checking {len(planned.expected)} files of {remote}", planned.size, verifier.READS) as shown:
            problems = verifier.remote_problems(storage, planned, lambda path, size: shown(_short(path), size))
    for problem in problems:
        console.print(f"[red]✗[/] {escape(problem.path)}: {escape(problem.why)}")
    if not problems:
        console.print("[bold green]✓[/] nothing broken")
        return
    if not fix:
        console.print(f"{len(problems)} broken: --fix repairs them")
        raise typer.Exit(1)
    if storage is None:
        console.print(f"[bold green]✓[/] deleted {len(verifier.repair_caches(problems))}, to build or download again")
        return
    with activity("repairing"):
        sent, removed = verifier.repair(project, storage, problems, unreadable=delete_unreadable)
    for path in sent:
        console.print(f"[green]↑[/] {escape(path)} uploaded again from the caches")
    for path in removed:
        console.print(f"[yellow]-[/] {escape(path)} deleted, for the next push to upload it again")
    if left := len(problems) - len(sent) - len(removed):
        console.print(
            f"{left} not repaired: not signed by a trusted key, or published, to publish again when files are missing, "
            "or else to remove first, or without a manifest, to push again, or see xcraft prune, or of an upstream "
            "copy, see xcraft push upstream, or of a compiler cache, see xcraft push ccache, or not "
            "confirmed lost, to check again, or see --delete-unreadable"
        )
        raise typer.Exit(1)


def _short(path: str) -> str:
    """Return `path` with its SHA-256, like those of the trees and of their generations, shortened, for its line."""
    return re.sub(r"[0-9a-f]{64}", lambda m: m[0][:12], path)
