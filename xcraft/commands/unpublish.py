"""xcraft unpublish."""

from __future__ import annotations

from typing import Annotated

import typer
from pydantic import ValidationError

from xcraft.commands import Maintenance, To, remote_storage, unprepared_project
from xcraft.display import activity, console
from xcraft.distribution import upload
from xcraft.project import INTERNAL, Publish


def unpublish(
    stage: Annotated[str, typer.Option("--stage", help="The stage to remove.", show_default=False)],
    to: To = "dev",
    _maintenance: Maintenance = None,
) -> None:
    """Remove a stage of the release from the remote storage, with all its snapshots, like the CI of a closed pull
    request.

    All its snapshots, repositories and ISOs, and what xcraft keeps of them, for the release of xcraft.toml.

    Its files are its own, copies of the builds and of the upstream packages, or development builds, which nothing else
    refers to: the other stages, the builds and the upstream copy are left as they are.
    """
    project = unprepared_project()
    try:
        Publish.model_validate(project.config.publish.model_dump() | {"stage": stage})
    except ValidationError as e:
        msg = "stage must start with a letter, digit or underscore and contain only letters, digits, _, - or ."
        raise typer.BadParameter(msg, param_hint="--stage") from e
    storage, release = remote_storage(project, to), project.config.publish.release
    if not release:
        msg = "no release: see [publish] in xcraft.toml"
        raise typer.BadParameter(msg)
    trees = [f"{kind}/{release}/{stage}" for kind in ("repos", "isos")]
    with activity(f"removing the stage {stage}"):
        removed = upload.remove_trees(project, storage, [*trees, *(f"{INTERNAL}/inputs/{tree}" for tree in trees)])
    console.print(f"removed {removed} files of the stage {stage}" if removed else f"no stage {stage} to remove")
