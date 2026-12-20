"""xcraft branch."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Annotated

import typer

from xcraft import branches
from xcraft.commands import remote_storage
from xcraft.display import console
from xcraft.distribution.upload import INPUTS, SnapshotInputs, inputs_tree
from xcraft.process import git, run
from xcraft.project import Project, StorageName
from xcraft.storage import trees

app = typer.Typer(
    name="branch",
    help="Make the official branches: the maintenance and embargo branches of the releases, and previews.",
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


_Release = Annotated[
    str | None,
    typer.Option(help="The release whose latest snapshot it starts from, the one of \\[publish] by default."),
]
_Stage = Annotated[str, typer.Option(help="Stage whose latest snapshot is the release users have.")]
_From = Annotated[
    StorageName,
    typer.Option("--from", help="Remote storage of the stage, by its name in xcraft.toml, \\[remote.<name>]."),
]
_At = Annotated[str | None, typer.Option(help="The commit of the release, rather than that of its latest snapshot.")]

_DECLARATION = re.compile(rf"^({'|'.join(branches.DECLARATIONS)})\s*=.*\n?", re.MULTILINE)
"""A line declaring the line of a branch in xcraft.toml, at its top, before its first table."""


def _declared(config: str, kind: str, name: str) -> str:
    """Return the text of xcraft.toml `config` declaring the line `kind` of `name`, as its first line, rather than the
    one it declared, like the maintenance branch of a fix released before.
    """
    top, table, tables = f"\n{config}".partition("\n[")
    return f'{kind} = "{name}"\n' + _DECLARATION.sub("", top[1:]) + table + tables


def _start(project: Project, kind: str, name: str, start: str, message: str) -> str:
    """Make the official branch of the line `kind` of `name`, like maint/9.0, from the commit `start`, with a first
    commit declaring it in xcraft.toml, and return the branch. The checkout is left as it is.
    """
    branch, repo = branches.PREFIXES[kind] + name, str(project.root)
    try:
        git("-C", repo, "cat-file", "-e", f"{start}^{{commit}}")
    except subprocess.CalledProcessError as e:
        msg = f"the commit to start {branch} from, {start}, is not in the repository: fetch it"
        raise RuntimeError(msg) from e
    if git("-C", repo, "for-each-ref", f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        msg = f"{branch} exists already"
        raise RuntimeError(msg)
    path = git("-C", repo, "rev-parse", "--show-prefix") + "xcraft.toml"
    config = _declared(git("-C", repo, "show", f"{start}:{path}") + "\n", kind, name)
    blob = run(["git", "-C", repo, "hash-object", "-w", "--stdin"], capture=True, input=config)
    with project.tmp_dir("branch-index") as work:
        env = {**os.environ, "GIT_INDEX_FILE": str(work / "index")}
        run(["git", "-C", repo, "read-tree", start], env=env)
        run(["git", "-C", repo, "update-index", "--cacheinfo", f"100644,{blob.stdout.strip()},{path}"], env=env)
        tree = run(["git", "-C", repo, "write-tree"], capture=True, env=env).stdout.strip()
    git("-C", repo, "branch", branch, git("-C", repo, "commit-tree", tree, "-p", start, "-m", message))
    return branch


def _check_name(kind: str, name: str) -> None:
    if not re.fullmatch(branches.LINE_NAME, name):
        msg = f"the name of the {kind} branch, {name}, isn't letters, digits, ., _ and -, from a letter or a digit"
        raise RuntimeError(msg)


@app.command()
def maint(
    name: Annotated[
        str | None, typer.Argument(help="The name of the branch, like 9.0 or xsa-123: the release by default.")
    ] = None,
    release: _Release = None,
    stage: _Stage = "stable",
    from_: _From = "main",
    at: _At = None,
) -> None:
    """Make the maintenance branch maint/<name> of a release, at the commit its latest snapshot was made from, with a
    first commit declaring maintenance = "<name>" in xcraft.toml: its builds, and those of its branches, are numbered
    +b<n>.<m> after the release's, see docs/build-numbering-design.md. The checkout is left as it is.
    """
    project = Project.find()
    release = release or project.config.publish.release
    _check_name("maintenance", name := name or release)
    commit = at or _released(project, release, stage, from_)
    message = (
        f"Start the maintenance branch {name}\n\nIts xcraft.toml declares the maintenance branch, so that its builds "
        "and those of its branches are numbered +b<n>.<m>, after those of the release.\n"
    )
    branch = _start(project, "maintenance", name, commit, message)
    console.print(
        f"[bold green]✓[/] created {branch} from {commit[:12]}, with its line in xcraft.toml. Make fixes on branches "
        "off it, then merge them into it."
    )


@app.command()
def embargo(
    name: Annotated[str, typer.Argument(help="The name of the embargo, like xsa-123.")],
    release: _Release = None,
    stage: _Stage = "stable",
    from_: _From = "main",
    at: _At = None,
) -> None:
    """Make the embargo branch embargo/<name> of a release, at the commit its latest snapshot was made from, with a
    first commit declaring embargo = "<name>" in xcraft.toml: a maintenance branch whose builds go to the private
    remote storage only, until the release of the embargo, see docs/embargo-design.md. The checkout is left as it is.
    """
    project = Project.find()
    _check_name("embargo", name)
    commit = at or _released(project, release or project.config.publish.release, stage, from_)
    message = (
        f"Start the embargo {name}\n\nIts xcraft.toml declares the embargo, so that its builds and those of its "
        "branches are numbered as those of a maintenance branch, and go to the private remote storage only.\n"
    )
    branch = _start(project, "embargo", name, commit, message)
    console.print(
        f"[bold green]✓[/] created {branch} from {commit[:12]}, with its line in xcraft.toml. Make the fix on branches "
        "off it, in the private repository, then merge them into it."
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
    """Make the branch of a preview, preview/<name>, from the main branch, with a first commit declaring
    preview = "<name>" in xcraft.toml: its builds, and those of its branches, are numbered +b<n>.0.<name>.<c>, see
    docs/build-numbering-design.md. The checkout is left as it is.
    """
    project = Project.find()
    if not re.fullmatch(branches.PREVIEW_NAME, name):
        msg = (
            f"the name of the preview, {name}, isn't lowercase letters and numbers without leading zeros, "
            "from a letter, so rpm can't order its builds by it"
        )
        raise RuntimeError(msg)
    main = project.config.main_branch
    if not (start := branches.revision_commit(project, at) if at else branches.tip(project, main)):
        msg = f"{at or main} isn't in the repository: fetch it"
        raise RuntimeError(msg)
    path = git("-C", str(project.root), "rev-parse", "--show-prefix") + "xcraft.toml"
    if _DECLARATION.search(("\n" + git("-C", str(project.root), "show", f"{start}:{path}")).partition("\n[")[0]):
        msg = f"the xcraft.toml of {start[:12]} declares a line already: start from {main}"
        raise RuntimeError(msg)
    message = (
        f"Start the preview {name}\n\nIts xcraft.toml declares the preview, so that its builds and those of its "
        f"branches are numbered +b<n>.0.{name}.<c>.\n"
    )
    branch = _start(project, "preview", name, start, message)
    console.print(
        f"[bold green]✓[/] created {branch} from {start[:12]}, with its preview in xcraft.toml. Make changes on "
        "branches off it, then merge them into it, and merge the main branch into it."
    )
