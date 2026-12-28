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


def _advice(count: int, remote: str | None) -> str:
    found = f"Found {count} problem{'s' if count != 1 else ''}"
    if remote is None:
        return (
            f"{found} in the local cache.\nRun xcraft verify --fix to remove damaged cache entries. "
            "xcraft can download or rebuild them when needed."
        )
    return (
        f"{found} on {remote}. Review the affected paths before adding --fix to this command. "
        "It can delete data. Do not run repairs during a push or publication."
    )


def verify(
    paths: Annotated[
        list[str] | None,
        typer.Argument(
            help="Limit the remote check to these paths, for example .xcraft/isos/aarch64/. Requires --remote.",
            metavar="PATH",
            show_default=False,
        ),
    ] = None,
    remote: Annotated[
        StorageName | None,
        typer.Option(
            "--remote",
            metavar="NAME",
            help="Check this remote from xcraft.toml instead of local caches.",
        ),
    ] = None,
    published: Annotated[
        bool,
        typer.Option(
            "--published",
            help="Also download and check published repositories and ISOs. This can be slow. Requires --remote. "
            "Most published files are copies of files already checked.",
        ),
    ] = False,
    fix: Annotated[
        bool,
        typer.Option(
            "--fix",
            help="Repair or delete damaged entries. Review the deletion rules above before using this option. Not "
            "while a push or a publication runs.",
        ),
    ] = False,
    delete_unreadable: Annotated[
        bool,
        typer.Option(
            "--delete-unreadable",
            help="Allow deletion when S3 confirms an object exists but repeatedly fails to return it. Rule out a "
            "storage outage first. Requires --remote and --fix.",
        ),
    ] = False,
) -> None:
    """Check the integrity of local caches or remote files.

    By default, check cached source archives, ISOs and builds. With --remote, xcraft needs credentials to list
    objects. It downloads files and compares checksums with the values in their paths, signed manifests or
    repository metadata. Use xcraft login REMOTE to save credentials.

    The check exits with status 1 if it finds problems, unless --fix handles all of them. Removing a damaged entry
    can count as a repair. This does not mean its contents have been restored.

    Repairs can delete data. Do not run remote repairs during a push or publication. Locally, --fix removes damaged
    cache entries so xcraft can download or rebuild them later.

    On a remote, xcraft can upload matching local copies. If S3 confirms a loss, xcraft may delete a source archive,
    a base image blob, an entire build or an entire ISO. A later push can replace them.

    For compiler caches, upstream copies and latest snapshots, xcraft can remove individual files. Push the affected
    cache or upstream files again, or republish the stage for latest. Dated snapshots and cumulative repository
    metadata in latest need separate recovery. See docs/publishing.md.
    """
    project = unprepared_project()
    if msg := (
        "Specify --remote when checking individual storage paths."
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
        with transfers(f"Checking {len(planned.expected)} files of {remote}", planned.size) as shown:
            problems = verifier.remote_problems(storage, planned, lambda path, size: shown(_short(path), size))
    for problem in problems:
        console.print(f"[red]✗[/] {escape(problem.path)}: {escape(problem.why)}")
    if not problems:
        console.print("[bold green]✓[/] No integrity problems found.")
        return
    if not fix:
        console.print(_advice(len(problems), remote))
        raise typer.Exit(1)
    if storage is None:
        console.print(
            f"[bold green]✓[/] Damaged cache entries removed: {len(verifier.repair_caches(problems))}. "
            "xcraft will rebuild or download them when needed."
        )
        return
    with activity("repairing"):
        sent, removed = verifier.repair(project, storage, problems, unreadable=delete_unreadable)
    for path in sent:
        console.print(f"[green]↑[/] {escape(path)}: uploaded matching files from the local cache.")
    for path in removed:
        console.print(f"[yellow]-[/] {escape(path)}: {verifier.removal_message(path, str(remote))}")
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
