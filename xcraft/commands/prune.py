"""xcraft prune."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Annotated

import typer

from xcraft.builds.cache import BuildError
from xcraft.commands import remote_storage, staged, unprepared_project
from xcraft.display import activity, amount, console
from xcraft.distribution import prune as pruner
from xcraft.distribution.upload import DATED
from xcraft.project import StorageName

if TYPE_CHECKING:
    from xcraft.project import Project


def _advice(project: Project, to: str, path: str) -> str:
    """Return how to remove the snapshot whose file `path` can't be read from the storage `to`, if xcraft unpublish can:
    a dated one of the release, but of the stable stage.
    """
    parts = path.split("/")
    if len(parts) != 5 or parts[1] != project.config.publish.release or not DATED.fullmatch(parts[3]):  # noqa: PLR2004
        return ""
    stage, snapshot = parts[2:4]
    if staged(project, stage).config.publish.is_stable(to):
        return ""
    return (
        " As a last resort, only if you confirm the snapshot is damaged and no longer needed, remove it with "
        f"xcraft unpublish --to {to} --stage {stage} --snapshot {snapshot}"
    )


def prune(
    keep_days: Annotated[
        int,
        typer.Option(
            "--keep-days",
            min=0,
            help="Keep builds and ISOs pushed within this many days, even if unpublished.",
            metavar="DAYS",
        ),
    ] = pruner.GRACE,
    dry_run: Annotated[
        bool, typer.Option("-n", "--dry-run", help="List planned deletions and cancellations without applying them.")
    ] = False,
    to: Annotated[
        StorageName, typer.Option("--to", help="Select the remote to clean by its name in xcraft.toml.")
    ] = "dev",
) -> None:
    """Delete old remote builds and ISOs unused by published snapshots.

    Do not run during publication. A publication may still need files selected for deletion. Preview the changes
    first with xcraft prune --dry-run.

    xcraft keeps builds and ISOs referenced by any dated or latest snapshot, plus recent uploads. If xcraft cannot
    read a listed publication, it stops before deleting anything. For snapshots without a manifest, it keeps
    possible matches.

    Pruning also removes files from generations no longer in the manifest and cancels uploads left unfinished for
    more than a day. Schedule it in CI outside publication windows. See snapshot_days for dated snapshot retention.
    """
    project = unprepared_project()
    storage = remote_storage(project, to, remove=True)
    with activity("finding the builds and ISOs no publication has"):
        try:
            found = pruner.pruned(storage, keep_days, dt.datetime.now(dt.UTC))
        except pruner.UnreadableError as e:
            msg = f"{e}{_advice(project, to, e.path)}"
            raise BuildError(msg) from e
    for tree in found.trees:
        console.print(f"{'would remove' if dry_run else 'removing'} {tree}")
    for upload in found.uploads:
        console.print(f"{'would cancel' if dry_run else 'cancelling'} the unfinished upload to {upload.path}")
    isos = sum(tree.startswith(f"{pruner.ISOS}/") for tree in found.trees)
    summary = f"{len(found.trees) - isos} builds, {isos} ISOs, {len(found.files)} files, {amount(found.size)}"
    if found.uploads:
        summary += f", {len(found.uploads)} unfinished uploads"
    if dry_run:
        console.print(f"would remove {summary}")
        return
    with activity(f"removing {summary}"):
        pruner.prune(project, storage, found)
    console.print(f"[bold green]✓[/] removed {summary}")
