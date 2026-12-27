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
        ". If trying again doesn't help, the snapshot is damaged. Remove it: "
        f"xcraft unpublish --to {to} --stage {stage} --snapshot {snapshot}"
    )


def prune(
    keep_days: Annotated[
        int,
        typer.Option(
            "--keep-days",
            min=0,
            help="Keep the builds and ISOs pushed in the last DAYS days, published or not.",
            metavar="DAYS",
        ),
    ] = pruner.GRACE,
    dry_run: Annotated[bool, typer.Option("-n", "--dry-run", help="Show what would be removed.")] = False,
    to: Annotated[
        StorageName, typer.Option("--to", help="Remote storage to remove from, by its name in xcraft.toml.")
    ] = "dev",
) -> None:
    """Remove from the remote storage the builds and ISOs that no publication uses, pushed more than --keep-days ago.

    What is published is the reference: the builds of the snapshots of the repositories of all the stages, dated or
    latest, are kept, a starting point for a fix, as long as the snapshots are, see snapshot_days, and the ISOs of the
    snapshots of the ISOs; and so are those pushed in the last --keep-days days, for a publication failing. The files of
    the generations of the trees their manifests do not have anymore go too, and the uploads unfinished for more than a
    day are cancelled. It must not run during a publication, which may copy a build it removes. It fails, removing
    nothing, when a publication listed cannot be read.

    Run it as a scheduled job of CI.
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
