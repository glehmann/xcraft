"""xcraft unpublish."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft.commands import remote_storage, staged, unprepared_project
from xcraft.display import activity, console
from xcraft.distribution import upload
from xcraft.distribution.publish import snapshot_tree
from xcraft.distribution.released import inputs_tree
from xcraft.project import StorageName


def unpublish(
    stage: Annotated[str, typer.Option("--stage", help="Select the stage to delete from.", show_default=False)],
    snapshots: Annotated[
        list[str] | None,
        typer.Option(
            "--snapshot",
            metavar="DATE",
            help="Delete only this dated snapshot, for example 2026-12-26 or 2026-12-26.2. Repeatable.",
            show_default=False,
        ),
    ] = None,
    to: Annotated[
        StorageName, typer.Option("--to", help="Select the remote to delete from by its name in xcraft.toml.")
    ] = "dev",
) -> None:
    """Delete a remote stage or selected dated snapshots.

    Without --snapshot, xcraft deletes the entire stage for the release in xcraft.toml, including latest, all dated
    repositories and all ISOs. There is no confirmation prompt. The stable stage is protected.

    Use --snapshot to delete only the specified dated snapshots without reading them first, even if they are
    incomplete or damaged. This keeps latest. Other stages, stored builds and the upstream copy are unaffected.
    """
    if unknown := [s for s in snapshots or [] if not upload.DATED.fullmatch(s)]:
        msg = f"Invalid dated snapshots: {', '.join(unknown)}. Use a date such as 2026-12-26 or 2026-12-26.2."
        raise typer.BadParameter(msg, param_hint="--snapshot")
    project = staged(unprepared_project(), stage)
    if project.config.publish.is_stable(to):
        msg = f"{stage} is the stable stage on {to}. Neither the stage nor its snapshots can be removed."
        raise typer.BadParameter(msg)
    storage, release = remote_storage(project, to, remove=True), project.config.publish.release
    if not release:
        msg = "No release configured. Check [publish] in xcraft.toml."
        raise typer.BadParameter(msg)
    for snapshot in dict.fromkeys(snapshots or []):
        with activity(f"removing the snapshot {snapshot} of {stage}"):
            removed = upload.remove_trees(
                project, storage, [snapshot_tree(project, kind, snapshot) for kind in ("repos", "isos")]
            )
        console.print(
            f"Removed {removed} files from snapshot {snapshot} of stage {stage}."
            if removed
            else f"No files to remove for snapshot {snapshot} of stage {stage}."
        )
    if snapshots:
        return
    trees = [f"{kind}/{release}/{stage}" for kind in ("repos", "isos")]
    with activity(f"removing the stage {stage}"):
        removed = upload.remove_trees(project, storage, [*trees, *map(inputs_tree, trees)])
    console.print(
        f"Removed {removed} files from stage {stage}." if removed else f"No files to remove for stage {stage}."
    )
