"""xcraft branch."""

from __future__ import annotations

import subprocess
from typing import Annotated

import typer

from xcraft.branches import maintenance
from xcraft.commands import remote_storage
from xcraft.display import console
from xcraft.distribution.upload import INPUTS, SnapshotInputs, inputs_tree
from xcraft.process import git
from xcraft.project import Project, StorageName
from xcraft.storage import trees

app = typer.Typer(
    name="branch", help="Make the official branches: the maintenance and embargo branches of the releases."
)


def _released(project: Project, release: str, stage: str, source: StorageName) -> str:
    """Return the commit the latest snapshot of `stage` of `release` in `source` was made from, as the signed inputs of
    its publication record it.
    """
    storage, latest = remote_storage(project, source, write=False), f"repos/{release}/{stage}/latest"
    with project.tmp_dir("branch-inputs") as work:
        if not trees.download_tree(storage, inputs_tree(latest), work / "inputs"):
            msg = f"no published snapshot in {latest}, signed by a key of remote.{source}"
            raise RuntimeError(msg)
        inputs = SnapshotInputs.model_validate_json((work / "inputs" / INPUTS).read_bytes())
        # written after the manifest: those of the previous snapshot, the publication interrupted between them
        if inputs.files != trees.read_manifest(storage, latest):
            msg = (
                f"the publication of {latest} was interrupted, so what it was made from isn't recorded: give its "
                "commit with --at"
            )
            raise RuntimeError(msg)
        if not (commit := inputs.commit):
            msg = (
                f"{latest} was published before the commits of snapshots were recorded, so its commit is unknown: give "
                "it with --at"
            )
            raise RuntimeError(msg)
        if commit.endswith("-dirty"):
            msg = f"{latest} was published from a checkout with changes, {commit}: give its commit with --at"
            raise RuntimeError(msg)
    return commit


_Release = Annotated[str | None, typer.Argument(help="The release, the one of \\[publish] by default.")]
_Stage = Annotated[str, typer.Option(help="Stage whose latest snapshot is the release users have.")]
_From = Annotated[
    StorageName,
    typer.Option("--from", help="Remote storage of the stage, by its name in xcraft.toml, \\[remote.<name>]."),
]
_At = Annotated[str | None, typer.Option(help="The commit of the release, rather than that of its latest snapshot.")]


def _create(project: Project, branch: str, release: str | None, stage: str, source: StorageName, at: str | None) -> str:
    """Create the maintenance branch `branch` at the commit of the latest snapshot of `stage` of `release`, or at `at`,
    and return the commit.
    """
    commit = at or _released(project, release or project.config.publish.release, stage, source)
    repo = str(project.root)
    try:
        git("-C", repo, "cat-file", "-e", f"{commit}^{{commit}}")
    except subprocess.CalledProcessError as e:
        msg = f"the commit of the release, {commit}, is not in the repository: fetch it"
        raise RuntimeError(msg) from e
    if git("-C", repo, "for-each-ref", f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        msg = f"{branch} exists already"
        raise RuntimeError(msg)
    git("-C", repo, "branch", branch, commit)
    if branch not in maintenance(project):
        git("-C", repo, "branch", "-D", branch)
        msg = f"{branch} is of none of the maintenance_branches: {', '.join(project.config.maintenance_branches)}"
        raise RuntimeError(msg)
    return commit


@app.command()
def maint(release: _Release = None, stage: _Stage = "stable", from_: _From = "main", at: _At = None) -> None:
    """Make the maintenance branch of a release, maint/<release> by default, from the first pattern of
    maintenance_branches, at the commit its latest snapshot was made from: the branches forked from it get maintenance
    builds, numbered after the release's, see docs/builds.md.
    """
    project = Project.find()
    if not project.config.maintenance_branches:
        msg = "no maintenance branches: see maintenance_branches in xcraft.toml"
        raise RuntimeError(msg)
    branch = project.config.maintenance_branches[0].replace("*", release or project.config.publish.release)
    commit = _create(project, branch, release, stage, from_, at)
    console.print(
        f"[bold green]✓[/] created {branch} from {commit[:12]}. Make fixes on branches off it, then merge them into it."
    )


@app.command()
def embargo(
    name: Annotated[str, typer.Argument(help="The name of the embargo, like xsa-123.")],
    release: _Release = None,
    stage: _Stage = "stable",
    from_: _From = "main",
    at: _At = None,
) -> None:
    """Make the embargo branch of a release, embargo/<name> with the first pattern of embargo_branches, at the commit
    its latest snapshot was made from: a maintenance branch whose builds go to the private remote storage only, until
    the release of the embargo, see docs/embargo-design.md.
    """
    project = Project.find()
    if not project.config.embargo_branches:
        msg = "no embargo branches: see embargo_branches in xcraft.toml"
        raise RuntimeError(msg)
    branch = project.config.embargo_branches[0].replace("*", name)
    commit = _create(project, branch, release, stage, from_, at)
    console.print(
        f"[bold green]✓[/] created {branch} from {commit[:12]}. Make the fix on branches off it, in the private "
        "repository, then merge them into it."
    )

