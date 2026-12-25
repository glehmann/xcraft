"""xcraft verify."""

from __future__ import annotations

import re
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.commands import remote_storage, unprepared_project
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
            "a compiler cache, of a copy of the upstream packages, or of a latest snapshot, only the files lost, for "
            "the next push or publication to write them again; the dated snapshots are checked, not repaired. Not "
            "while a push or a publication runs, see docs/publishing.md. In the local caches: delete what is broken, "
            "so that it is built or downloaded again.",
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
    if msg := (
        "specify --remote to check individual storage paths"
        if paths and remote is None
        else "--published requires --remote"
        if published and remote is None
        else "--delete-unreadable requires both --remote and --fix"
        if delete_unreadable and (remote is None or not fix)
        else None
    ):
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
        console.print("[bold green]✓[/] no integrity problems found")
        return
    if not fix:
        console.print(f"{len(problems)} broken. Run with --fix to attempt repairs.")
        raise typer.Exit(1)
    if storage is None:
        console.print(
            f"[bold green]✓[/] removed {len(verifier.repair_caches(problems))} broken from the caches. "
            "They are rebuilt or downloaded again when needed."
        )
        return
    with activity("repairing"):
        sent, removed = verifier.repair(project, storage, problems, unreadable=delete_unreadable)
    for path in sent:
        console.print(f"[green]↑[/] {escape(path)}: uploaded a matching copy from the local cache")
    for path in removed:
        console.print(f"[yellow]-[/] {escape(path)}: deleted so the next push can upload it again")
    if left := len(problems) - len(sent) - len(removed):
        console.print(
            f"{left} not repaired. What to do depends on the kind of problem, shown above:\n"
            "  published snapshot: run xcraft publish again for a latest one; as a last resort, remove a dated one\n"
            "  metadata of the latest snapshot of a cumulative stage: restore them by hand, from a copy like a mirror\n"
            "  no manifest: push again, or run xcraft prune\n"
            "  upstream copy or compiler cache: run xcraft push upstream or xcraft push ccache\n"
            "  not signed by a trusted key: check the trusted_keys of the remote\n"
            "  unreadable: verify again later; only once a storage outage is ruled out, --delete-unreadable deletes it"
        )
        raise typer.Exit(1)


def _short(path: str) -> str:
    """Return `path` with its SHA-256, like those of the trees and of their generations, shortened, for its line."""
    return re.sub(r"[0-9a-f]{64}", lambda m: m[0][:12], path)
