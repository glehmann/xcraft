"""xcraft mirror."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.commands import remote_storage, staged, unprepared_project
from xcraft.display import activity, console
from xcraft.distribution import mirror as mirrors
from xcraft.project import StorageName
from xcraft.signing import key_signer


def mirror(
    dest: Annotated[Path, typer.Argument(help="Local directory served by rsync.")],
    stage: Annotated[str, typer.Option("--stage", help="Select the stage to mirror.", show_default=False)],
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Check the local copy and download missing or damaged files again. Exit 1 if any problems were "
            "found, even after successful repairs.",
        ),
    ] = False,
    source: Annotated[StorageName, typer.Option("--from", help="Select the source remote.")] = "main",
) -> None:
    """Copy a stage's latest repositories and ISOs to a local directory served by rsync.

    Run after each publication and periodically. xcraft reads the public endpoint without S3 credentials, preserves
    remote paths and timestamps and hard-links unchanged files. Each latest symlink switches atomically after
    verification against a trusted signed manifest. If the signature is untrusted, that copy stays unchanged and the
    command fails.
    """
    project = staged(unprepared_project(), stage)
    storage, trusted = remote_storage(project, source, write=False), key_signer(project)
    if check:
        with activity(f"checking the copy of {stage}"):
            problems, repaired = mirrors.checked(project, storage, dest.absolute(), trusted)
        for problem in problems:
            console.print(f"[red]✗[/] {escape(problem)}")
        if problems:
            console.print(
                f"Problems found: {len(problems)}. Files replaced: {repaired}. "
                "Exiting with status 1 because the check found problems."
            )
            raise typer.Exit(1)
        console.print(f"[bold green]✓[/] The local copy of {stage} matches its manifests.")
        return
    with activity(f"copying the latest snapshots of {stage}"):
        changed = mirrors.mirrored(project, storage, dest.absolute(), trusted)
    console.print(
        f"[bold green]✓[/] Copied: {', '.join(changed)}" if changed else f"The local copy of {stage} is up to date."
    )
