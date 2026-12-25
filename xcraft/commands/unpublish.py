"""xcraft unpublish."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft.commands import remote_storage, staged, unprepared_project
from xcraft.display import activity, console
from xcraft.distribution import upload
from xcraft.project import INTERNAL, StorageName


def unpublish(
    stage: Annotated[str, typer.Option("--stage", help="The stage to remove.", show_default=False)],
    to: Annotated[
        StorageName, typer.Option("--to", help="Remote storage to remove from, by its name in xcraft.toml.")
    ] = "dev",
) -> None:
    """Remove a stage of the release from the remote storage, with all its snapshots, like the CI of a closed pull
    request.

    All its snapshots, repositories and ISOs, and what xcraft keeps of them, for the release of xcraft.toml.

    Its files are its own, copies of the builds and of the upstream packages, or development builds, which nothing else
    refers to: the other stages, the builds and the upstream copy are left as they are. The stable stage, the release
    users have, can't be removed.
    """
    project = staged(unprepared_project(), stage)
    if project.config.publish.is_stable(to):
        msg = f"{stage} is the stable stage of {to}, whose packages are never withdrawn, so it can't be removed"
        raise typer.BadParameter(msg)
    storage, release = remote_storage(project, to, remove=True), project.config.publish.release
    if not release:
        msg = "no release: see [publish] in xcraft.toml"
        raise typer.BadParameter(msg)
    trees = [f"{kind}/{release}/{stage}" for kind in ("repos", "isos")]
    with activity(f"removing the stage {stage}"):
        removed = upload.remove_trees(project, storage, [*trees, *(f"{INTERNAL}/inputs/{tree}" for tree in trees)])
    console.print(f"removed {removed} files of the stage {stage}" if removed else f"no stage {stage} to remove")
