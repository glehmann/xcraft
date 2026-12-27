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
    stage: Annotated[str, typer.Option("--stage", help="The stage to remove.", show_default=False)],
    snapshots: Annotated[
        list[str] | None,
        typer.Option(
            "--snapshot",
            metavar="DATE",
            help="Remove only this dated snapshot of the stage, like 2026-12-26 or 2026-12-26.2. Repeatable.",
            show_default=False,
        ),
    ] = None,
    to: Annotated[
        StorageName, typer.Option("--to", help="Remote storage to remove from, by its name in xcraft.toml.")
    ] = "dev",
) -> None:
    """Remove a stage of the release from the remote storage, with all its snapshots, like the CI of a closed pull
    request, or only some of its dated snapshots.

    All its snapshots, repositories and ISOs, and what xcraft keeps of them, for the release of xcraft.toml.

    Its files are its own, copies of the builds and of the upstream packages, or development builds, which nothing else
    refers to: the other stages, the builds and the upstream copy are left as they are. The stable stage, the release
    users have, can't be removed.

    With --snapshot, remove the repositories and ISOs of that date only. Nothing of them is read, so it also removes a
    snapshot that is incomplete or damaged, like after a failed publication. The latest snapshot is a copy of its own,
    and stays.
    """
    if unknown := [s for s in snapshots or [] if not upload.DATED.fullmatch(s)]:
        msg = f"not a dated snapshot, like 2026-12-26 or 2026-12-26.2: {', '.join(unknown)}"
        raise typer.BadParameter(msg, param_hint="--snapshot")
    project = staged(unprepared_project(), stage)
    if project.config.publish.is_stable(to):
        msg = f"{stage} is the stable stage of {to}, whose packages are never withdrawn, so it can't be removed"
        raise typer.BadParameter(msg)
    storage, release = remote_storage(project, to, remove=True), project.config.publish.release
    if not release:
        msg = "no release: see [publish] in xcraft.toml"
        raise typer.BadParameter(msg)
    for snapshot in dict.fromkeys(snapshots or []):
        with activity(f"removing the snapshot {snapshot} of {stage}"):
            removed = upload.remove_trees(
                project, storage, [snapshot_tree(project, kind, snapshot) for kind in ("repos", "isos")]
            )
        console.print(
            f"removed {removed} files of the snapshot {snapshot} of {stage}"
            if removed
            else f"no snapshot {snapshot} of {stage} to remove"
        )
    if snapshots:
        return
    trees = [f"{kind}/{release}/{stage}" for kind in ("repos", "isos")]
    with activity(f"removing the stage {stage}"):
        removed = upload.remove_trees(project, storage, [*trees, *map(inputs_tree, trees)])
    console.print(f"removed {removed} files of the stage {stage}" if removed else f"no stage {stage} to remove")
