"""xcraft branch."""

from __future__ import annotations

import os
import re
from typing import Annotated

import typer

from xcraft import branches
from xcraft.display import console
from xcraft.distribution.released import UnrecordedReleaseError, released_commit
from xcraft.process import git, run
from xcraft.project import Project, StorageName

app = typer.Typer(
    name="branch",
    help="Create maintenance, embargo or preview branches.",
)


def _released(project: Project, release: str, stage: str | None, source: StorageName | None) -> str:
    """Return the commit the latest snapshot of `stage` of `release` in `source` was made from, as the signed inputs of
    its publication record it, see released_commit(): by default, of the stable stage, see Publish.stable.
    """
    stable = project.config.publish.stable
    stage, source = stage or (stable.stage if stable else "stable"), source or (stable.storage if stable else "main")
    try:
        return released_commit(project, source, release, stage)
    except UnrecordedReleaseError as e:
        msg = f"{e}. Specify the release commit with --at."
        raise RuntimeError(msg) from None


_Release = Annotated[
    str | None,
    typer.Option(help="Use this release. Defaults to the release in \\[publish]."),
]
_Stage = Annotated[
    str | None,
    typer.Option(help="Select the release stage. Defaults to the stage in \\[publish.stable], then stable."),
]
_From = Annotated[
    StorageName | None,
    typer.Option(
        "--from",
        help="Select the source remote. Defaults to the remote in \\[publish.stable], then main.",
    ),
]
_At = Annotated[str | None, typer.Option(help="Start at this commit instead of the latest release snapshot.")]

_DECLARATION = re.compile(rf"^({'|'.join(branches.DECLARATIONS)})\s*=.*\n?", re.MULTILINE)
"""A line declaring the line of a branch in xcraft.toml, at its top, before its first table."""


def _declared(config: str, kind: str, name: str) -> str:
    """Return the text of xcraft.toml `config` declaring the line `kind` of `name`, as its first line, rather than the
    one it declared, like the maintenance branch of a fix released before.
    """
    top, table, tables = f"\n{config}".partition("\n[")
    return f'{kind} = "{name}"\n' + _DECLARATION.sub("", top[1:]) + table + tables


def _start(project: Project, kind: str, name: str, start: str, message: str) -> tuple[str, str]:
    """Make the official branch of the line `kind` of `name`, like maint/9.0, from the commit `start`, with a first
    commit declaring it in xcraft.toml, and return the branch and the commit it starts from. The checkout is left as it
    is.
    """
    branch, repo = branches.PREFIXES[kind] + name, str(project.root)
    if not (commit := branches.revision_commit(project, start)):
        msg = f"Commit {start} is missing, so {branch} can't start there. Retrieve the commit with git fetch"
        raise RuntimeError(msg)
    if git("-C", repo, "for-each-ref", f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        msg = f"Branch {branch} already exists."
        raise RuntimeError(msg)
    path = git("-C", repo, "rev-parse", "--show-prefix") + "xcraft.toml"
    config = _declared(git("-C", repo, "show", f"{commit}:{path}") + "\n", kind, name)
    blob = run(["git", "-C", repo, "hash-object", "-w", "--stdin"], capture=True, input=config)
    with project.tmp_dir("branch-index") as work:
        env = {**os.environ, "GIT_INDEX_FILE": str(work / "index")}
        run(["git", "-C", repo, "read-tree", commit], env=env)
        run(["git", "-C", repo, "update-index", "--cacheinfo", f"100644,{blob.stdout.strip()},{path}"], env=env)
        tree = run(["git", "-C", repo, "write-tree"], capture=True, env=env).stdout.strip()
    git("-C", repo, "branch", branch, git("-C", repo, "commit-tree", tree, "-p", commit, "-m", message))
    return branch, commit


def _start_fixes(
    kind: str, name: str | None, release: str | None, stage: str | None, source: StorageName | None, at: str | None
) -> None:
    """Make the `kind` branch of `name`, the release by default, from `at`, or else the commit of the release."""
    project = Project.find()
    release = release or project.config.publish.release
    name = name or release
    if not re.fullmatch(branches.LINE_NAME, name):
        msg = (
            f"Invalid {kind} branch name: {name}. Start with a letter or digit. Use only letters, digits, periods, "
            "underscores and hyphens."
        )
        raise RuntimeError(msg)
    private = kind == "embargo"
    message = (
        f"Start the {kind} branch {name}\n\nIts xcraft.toml declares it, so that its builds and those of its branches "
        "are numbered +b<n>.<m>, after those of the release"
        f"{', and go to the private storage only' if private else ''}.\n"
    )
    branch, commit = _start(project, kind, name, at or _released(project, release, stage, source), message)
    console.print(
        f"[bold green]✓[/] Created {branch} from {commit[:12]} and recorded it in the xcraft.toml of that "
        f"branch. Create branches from {branch} for fixes{', in the private repository' if private else ''}, "
        f"then merge them back into {branch}."
    )


@app.command()
def maint(
    name: Annotated[str | None, typer.Argument(help="Branch suffix, for example 9.0. Defaults to the release.")] = None,
    release: _Release = None,
    stage: _Stage = None,
    from_: _From = None,
    at: _At = None,
) -> None:
    """Create a maintenance branch from a release.

    xcraft starts maint/<name> at the commit of the latest release snapshot by default and commits maintenance =
    "<name>" in xcraft.toml. This branch and its descendants use +b<n>.<m> after the release's build number. Your
    checkout stays unchanged. See docs/build-numbering-design.md.
    """
    _start_fixes("maintenance", name, release, stage, from_, at)


@app.command()
def embargo(
    name: Annotated[str, typer.Argument(help="Embargo name, for example xsa-123.")],
    release: _Release = None,
    stage: _Stage = None,
    from_: _From = None,
    at: _At = None,
) -> None:
    """Create a maintenance branch for an embargoed fix.

    xcraft starts embargo/<name> at the commit of the latest release snapshot by default and commits embargo =
    "<name>" in xcraft.toml. Until the embargo ends, builds may go only to the private remote. Your checkout stays
    unchanged. See docs/embargo-design.md.
    """
    _start_fixes("embargo", name, release, stage, from_, at)


@app.command()
def preview(
    name: Annotated[
        str,
        typer.Argument(
            help="Start with a lowercase letter. Use lowercase letters and numbers without leading zeros, for "
            "example qcow2."
        ),
    ],
    at: Annotated[
        str | None, typer.Option(help="Start at this commit. Defaults to the tip of the main branch.")
    ] = None,
) -> None:
    """Create a preview branch from the main branch.

    xcraft creates preview/<name> and commits preview = "<name>" in xcraft.toml. This branch and its descendants use
    +b<n>.0.<name>.<c>. Your checkout stays unchanged. See docs/build-numbering-design.md.
    """
    project = Project.find()
    if not re.fullmatch(branches.PREVIEW_NAME, name):
        msg = (
            f"Invalid preview name: {name}. RPM needs a name it can sort. Start with a lowercase letter and "
            "use only lowercase letters and numbers without leading zeros."
        )
        raise RuntimeError(msg)
    main = project.config.main_branch
    if not (start := branches.revision_commit(project, at) if at else branches.tip(project, main)):
        msg = f"Revision {at or main} is missing from this repository. Retrieve it with git fetch"
        raise RuntimeError(msg)
    if branches.config_at(project, start).keys() & {*branches.DECLARATIONS}:
        msg = (
            f"xcraft.toml at {start[:12]} already declares a maintenance, embargo or preview branch. Start the "
            f"preview from {main}."
        )
        raise RuntimeError(msg)
    message = (
        f"Start the preview {name}\n\nIts xcraft.toml declares the preview, so that its builds and those of its "
        f"branches are numbered +b<n>.0.{name}.<c>.\n"
    )
    branch, _ = _start(project, "preview", name, start, message)
    console.print(
        f"[bold green]✓[/] Created {branch} from {start[:12]} and recorded the preview in the xcraft.toml of "
        f"that branch. Create branches from {branch} for changes. Merge them and the main branch into {branch}."
    )
