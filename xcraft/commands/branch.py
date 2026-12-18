"""xcraft branch."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Annotated

import typer

from xcraft import branches
from xcraft.branches import maintenance
from xcraft.commands import remote_storage
from xcraft.display import console
from xcraft.distribution.upload import INPUTS, SnapshotInputs, inputs_tree
from xcraft.process import git, run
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


@app.command()
def preview(
    name: Annotated[
        str,
        typer.Argument(
            help="The name of the preview, like qcow2: lowercase letters and numbers without leading zeros, from a "
            "letter."
        ),
    ],
    at: Annotated[
        str | None, typer.Option(help="The commit to start from, rather than the tip of the main branch.")
    ] = None,
) -> None:
    """Make the branch of a preview, preview/<name> with the first pattern of preview_branches, from the main branch,
    with a first commit setting preview in xcraft.toml: its builds, and those of its branches, are numbered
    +b<n>.0.<name>.<c>, see docs/preview-design.md. The checkout is left as it is.
    """
    project = Project.find()
    if not project.config.preview_branches:
        msg = "no previews: see preview_branches in xcraft.toml"
        raise RuntimeError(msg)
    if not re.fullmatch(branches.PREVIEW_NAME, name):
        msg = (
            f"the name of the preview, {name}, isn't lowercase letters and numbers without leading zeros, "
            "from a letter, so rpm can't order its builds by it"
        )
        raise RuntimeError(msg)
    branch, repo = project.config.preview_branches[0].replace("*", name), str(project.root)
    main = project.config.main_branch
    if not (start := branches.revision_commit(project, at) if at else branches.tip(project, main)):
        msg = f"{at or main} isn't in the repository: fetch it"
        raise RuntimeError(msg)
    if git("-C", repo, "for-each-ref", f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        msg = f"{branch} exists already"
        raise RuntimeError(msg)
    path = git("-C", repo, "rev-parse", "--show-prefix") + "xcraft.toml"
    config = git("-C", repo, "show", f"{start}:{path}")
    if re.search(r"^preview\s*=", config, re.MULTILINE):
        msg = f"the xcraft.toml of {start[:12]} declares a preview already: start from {main}"
        raise RuntimeError(msg)
    blob = run(
        ["git", "-C", repo, "hash-object", "-w", "--stdin"], capture=True, input=f'preview = "{name}"\n{config}\n'
    )
    with project.tmp_dir("branch-index") as work:
        env = {**os.environ, "GIT_INDEX_FILE": str(work / "index")}
        run(["git", "-C", repo, "read-tree", start], env=env)
        run(["git", "-C", repo, "update-index", "--cacheinfo", f"100644,{blob.stdout.strip()},{path}"], env=env)
        tree = run(["git", "-C", repo, "write-tree"], capture=True, env=env).stdout.strip()
    message = (
        f"Start the preview {name}\n\nIts xcraft.toml declares the preview, so that its builds and those of its "
        f"branches are numbered +b<n>.0.{name}.<c>.\n"
    )
    commit = git("-C", repo, "commit-tree", tree, "-p", start, "-m", message)
    git("-C", repo, "branch", branch, commit)
    console.print(
        f"[bold green]✓[/] created {branch} from {start[:12]}, with its preview in xcraft.toml. Make changes on "
        "branches off it, then merge them into it, and merge the main branch into it."
    )
