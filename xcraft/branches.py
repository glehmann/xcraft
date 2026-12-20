"""Find the official fork point for build numbering in git or jj: main, maintenance, embargo or preview branches, the
line xcraft.toml declares. Embargo branches use private storage only. See docs/build-numbering-design.md.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pydantic import TypeAdapter

from xcraft import process
from xcraft.display import warn

if TYPE_CHECKING:
    from xcraft.project import Project


PREVIEW_NAME = r"^[a-z]+((0|[1-9][0-9]*)[a-z]+)*(0|[1-9][0-9]*)?$"
"""The names of the previews: rpm compares the punctuation of a release as a separator, and sorts the digits of the .0
before a name above the letters of the dist tag only for a name starting with a letter. It compares the digits as a
number too, so a name has no leading zeros, which would sort it like another one: qcow02 like qcow2."""


LINE_NAME = r"^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$"
"""The names of the maintenance and embargo branches, like 9.0 or xsa-123: those of branches of git."""

PREFIXES = {"preview": "preview/", "maintenance": "maint/", "embargo": "embargo/"}
"""The prefixes of the official branches of each line xcraft.toml declares, by setting: the main branch has none."""
DECLARATIONS = tuple(PREFIXES)
PUBLIC = r"master|[0-9]+\.[0-9]+|maint/[^/]+|stage/[^/]+/[^/]+"
"""The branches of origin whose history is public in both official repositories, see the repository rules of
docs/embargo-design.md: the main and version branches, then the maintenance and stage ones, which the private one
forbids."""
OLD_SETTINGS = ("maintenance_branches", "embargo_branches", "preview_branches")
"""The settings of the patterns of the official branches, which the fixed prefixes replace."""


class BranchError(RuntimeError):
    """Raised when the branch the builds are numbered against is not a maintenance branch or a preview fetched, or is
    ambiguous.
    """


class Fork(NamedTuple):
    """The fork point of the current branch with an official one, see fork_point()."""

    commit: str
    maintenance: bool
    """Whether it is a commit of a maintenance branch, rather than of the main branch."""
    others: tuple[str, ...] = ()
    """The fork points with the maintenance branches the current branch merges, whose build IDs it may keep."""
    branch: str = ""
    """The branch it is a commit of: the main one, or the one xcraft.toml declares."""
    preview: str | None = None


def git(project: Project, *args: str) -> str | None:
    """Return the stripped output of git in the project, None when it fails."""
    result = process.run(["git", "-C", str(project.root), *args], check=False, capture=True)
    return result.stdout.strip() if result.returncode == 0 else None


def parents(project: Project, commit: str) -> list[str]:
    """Return the parents of `commit`. For HEAD, $XCRAFT_PREVIOUS replaces the first one when it names a commit: CI
    gives it the branch before the push, whose builds it made, while those of the commits pushed with HEAD were not.
    """
    found = str(git(project, "rev-parse", f"{commit}^@") or "").split()
    if not found or not (previous := os.environ.get("XCRAFT_PREVIOUS", "")).strip("0"):
        return found
    if git(project, "rev-parse", commit) != git(project, "rev-parse", "HEAD"):
        return found
    if not (built := git(project, "rev-parse", "-q", "--verify", f"{previous}^{{commit}}")):
        warn(f"the commit {previous} of $XCRAFT_PREVIOUS isn't fetched, so the build IDs are checked against HEAD^")
        return found
    return [built, *found[1:]]


def revision_commit(project: Project, revision: str) -> str | None:
    """Return the commit of `revision`, or None: a revision of git, like master or a commit id, or else, in a checkout
    of jj colocated with git, a revset of jj of one revision, like a change id or @-.
    """
    if found := git(project, "rev-parse", "-q", "--verify", f"{revision}^{{commit}}"):
        return found
    commits = (_jj(project, revision, 'commit_id ++ "\\n"') or "").split()
    return commits[0] if len(commits) == 1 else None


def _jj(project: Project, revset: str, template: str) -> str | None:
    """Return what jj prints of `revset` with `template`, when the checkout is one of jj colocated with git, or None. jj
    snapshots its working copy first.
    """
    if not (top := git(project, "rev-parse", "--show-toplevel")) or not (Path(top) / ".jj").is_dir():
        return None
    if not shutil.which("jj"):
        return None
    found = process.run(["jj", "-R", top, "log", "-r", revset, "--no-graph", "-T", template], check=False, capture=True)
    return found.stdout if found.returncode == 0 else None


def commit(project: Project) -> str | None:
    """Return the commit of the checkout, None out of git: with jj, of its working copy, or its parent's while it is
    empty; with git, HEAD, as <commit>-dirty with changes.
    """
    if found := _jj(project, "@", 'commit_id ++ " " ++ empty ++ " " ++ parents.map(|c| c.commit_id()).join(" ")'):
        working, empty, *parents = found.split()
        return parents[0] if empty == "true" and len(parents) == 1 else working
    head = git(project, "rev-parse", "-q", "--verify", "HEAD")
    return head and (f"{head}-dirty" if git(project, "status", "--porcelain") else head)


def _main(project: Project) -> str | None:
    branch = project.config.main_branch
    return next(
        filter(None, (git(project, "rev-parse", "-q", "--verify", ref) for ref in (f"origin/{branch}", branch))), None
    )


_RELEASE_TAGS = "refs/tags/release/"
"""The tags of the published releases, which keep the commits of the maintenance branches removed since."""


def _branches(project: Project, patterns: list[str], *refs: str) -> dict[str, str]:
    """Return the commits of the branches of `patterns`, and of the `refs`, by name: the remote's, as last fetched, or
    else the local ones.
    """
    named = [*(f"refs/{p}/{pattern}" for pattern in patterns for p in ("heads", "remotes/origin")), *refs]
    found: dict[str, str] = {}
    listed = git(project, "for-each-ref", "--format=%(refname) %(*objectname) %(objectname)", *named)
    for line in (listed or "").splitlines():
        ref, commit = line.split()[:2]  # the commit of an annotated tag, else of the ref
        found[ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/")] = commit
    return found


def maintenance(project: Project) -> dict[str, str]:
    """Return the commits of the maintenance and embargo branches, and of the release tags, which keep the commits of
    the maintenance branches removed since, by name, see _branches(). The release tags select no line.
    """
    return _branches(project, [f"{PREFIXES['maintenance']}*", f"{PREFIXES['embargo']}*"], _RELEASE_TAGS)


def previews(project: Project) -> dict[str, str]:
    """Return the commits of the previews, by name, see _branches()."""
    return _branches(project, [f"{PREFIXES['preview']}*"])


def declarations(project: Project) -> dict[str, str]:
    """Return the lines xcraft.toml declares, by setting, like {"maintenance": "9.0"}: one at most."""
    return {kind: name for kind in DECLARATIONS if (name := getattr(project.config, kind)) is not None}


def declared(project: Project) -> str | None:
    """Return the official branch of the line xcraft.toml declares, like maint/9.0, or None for the main branch."""
    return next((PREFIXES[kind] + name for kind, name in declarations(project).items()), None)


def _output(project: Project, *args: str) -> str:
    """Return the stripped output of git in the project. Raise a BranchError when it fails."""
    if (found := git(project, *args)) is None:
        msg = f"git {args[0]} failed"
        raise BranchError(msg)
    return found


_SETTINGS = TypeAdapter(dict[str, object])


def config_at(project: Project, commit: str) -> dict[str, object]:
    """Return the settings of the xcraft.toml of the project at `commit`, empty when it has none, or an invalid one.
    Raise a BranchError when git cannot read it, like a blob missing from a partial clone.
    """
    if (text := git(project, "show", f"{commit}:./xcraft.toml")) is None:
        if _output(project, "ls-tree", commit, "--", "xcraft.toml"):
            msg = f"the xcraft.toml of {commit[:12]} can't be read: fetch it"
            raise BranchError(msg)
        return {}
    try:
        return _SETTINGS.validate_python(tomllib.loads(text))
    except tomllib.TOMLDecodeError:
        return {}


def trusted_main(project: Project, branch: str) -> str:
    """Return the main branch of the project as xcraft.toml has it on `branch` before the checkout goes to it: at the
    commit before the push, $XCRAFT_PREVIOUS, or else at the branch, the remote's as last fetched, or else the local
    one. The checkout's tells nothing, which a proposal may change. The checkout's for a branch not fetched.
    """
    before = os.environ.get("XCRAFT_PREVIOUS", "").strip("0") and os.environ["XCRAFT_PREVIOUS"]
    for ref in filter(None, (before, f"refs/remotes/origin/{branch}", f"refs/heads/{branch}")):
        if found := git(project, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}"):
            default = type(project.config).model_fields["main_branch"].default
            return str(config_at(project, found).get("main_branch", default))
    return project.config.main_branch


def expected(project: Project, branch: str) -> dict[str, str] | None:
    """Return the declaration of xcraft.toml on the official `branch`, by setting, like {"preview": "qcow2"} on
    preview/qcow2 and {} on the main branch, see trusted_main(), or None for another branch.
    """
    if prefixed := next(({k: branch.removeprefix(p)} for k, p in PREFIXES.items() if branch.startswith(p)), None):
        return prefixed
    return {} if branch == trusted_main(project, branch) else None


def destination(project: Project) -> str | None:
    """Return the official branch the checkout goes to: in GitHub Actions, the target of the pull request, or the branch
    pushed; in a pre-push hook of git, the remote branch; None when unknown, or when it goes to another branch, like the
    branch of a pull request. The branches of the checkout tell nothing: the commit of `jj new master preview/qcow2`
    may go to either.
    """
    pushed = os.environ.get("GITHUB_REF_NAME") if os.environ.get("GITHUB_REF_TYPE") == "branch" else None
    remote = os.environ.get("PRE_COMMIT_REMOTE_BRANCH", "").removeprefix("refs/heads/")
    if explicit := os.environ.get("GITHUB_BASE_REF") or pushed or remote:
        return explicit if expected(project, explicit) is not None else None
    return None


def tip(project: Project, branch: str) -> str | None:
    """Return the commit of the official `branch`, the remote's as last fetched, or else the local one, or None."""
    if branch == project.config.main_branch:
        return _main(project)
    return {**maintenance(project), **previews(project)}.get(branch)


_chains: dict[tuple[str, str], frozenset[str]] = {}


def _chain(project: Project, commit: str) -> frozenset[str]:
    """Return the commits of the first-parent chain of `commit`, read once."""
    if (str(project.root), commit) not in _chains:
        chain = git(project, "rev-list", "--first-parent", commit) or ""
        _chains[str(project.root), commit] = frozenset(chain.split())
    return _chains[str(project.root), commit]


def owner(project: Project, commit: str) -> str | None:
    """Return the official branch whose first-parent chain brought `commit`: the main branch, else a maintenance branch
    or a release tag, else a preview; None for no official branch.
    """
    if (main := _main(project)) and commit in _chain(project, main):
        return project.config.main_branch
    lines = {**maintenance(project), **previews(project)}
    return next((name for name, c in lines.items() if commit in _chain(project, c)), None)


def in_official(project: Project, entry: str, path: str | None = None, *, preview: bool = False) -> bool:
    """Return whether a spec of an official branch, see owner(), or of a preview with `preview`, has the whole changelog
    `entry`, in the pathspec `path` only, if given: the same entry elsewhere tells nothing.
    """
    tips = (
        [*previews(project).values()] if preview else [c for c in [_main(project), *maintenance(project).values()] if c]
    )
    header = entry.split("\n", 1)[0]
    found = git(project, "grep", "-l", "-F", "-e", header, *tips, "--", path or "*.spec") if tips and entry else None
    whole = re.compile(rf"^{re.escape(entry)}\s*(?:^\*|\Z)", re.MULTILINE)  # up to the next entry
    return any(whole.search(git(project, "show", spec) or "") for spec in (found or "").splitlines())


MERGE_DRIVER = "xcraft"
"""The merge driver of git merging the specs with xcraft merge-spec: the files of merge=xcraft."""


def configure_merge_driver(project: Project) -> None:
    """Make git run xcraft merge-spec as the merge driver of the files of merge=xcraft, in the configuration of the
    clone: git runs no command a committed file names.
    """
    attributes = project.root / ".gitattributes"
    if not attributes.is_file() or f"merge={MERGE_DRIVER}" not in attributes.read_text():
        return
    command = (
        f"{shlex.quote(str(Path(shutil.which('xcraft') or sys.argv[0]).absolute()))} merge-spec --path %P %O %A %B"
    )
    if git(project, "config", "--get", f"merge.{MERGE_DRIVER}.driver") != command:
        git(project, "config", f"merge.{MERGE_DRIVER}.name", "the release and changelog of the specs, by xcraft")
        git(project, "config", f"merge.{MERGE_DRIVER}.driver", command)


def _ancestor(project: Project, commit: str, of: str) -> bool:
    return git(project, "merge-base", "--is-ancestor", commit, of) is not None


def fork_point(project: Project) -> Fork | None:
    """Return the fork point of the current branch with the official branch of its line, which xcraft.toml declares, or
    None out of git: with a merge in progress, or a working copy of jj merging, where the merge forks from it, see
    heads(). On the main branch, it has the fork points with the maintenance branches the checkout merges too. Raise a
    BranchError when the history fetched cannot tell it, rather than number the builds as on another line: without the
    branch of the line, or for a preview, without the main branch, whose builds those of a preview are numbered after.
    """
    checkout, main_branch = heads(project), project.config.main_branch
    main = _main(project)
    fork = main and git(project, "merge-base", main, *checkout)
    if not (line := declared(project)):
        if not fork:
            return None
        maintained = {
            f
            for c in maintenance(project).values()
            if (f := git(project, "merge-base", c, *checkout)) and owner(project, f) not in (None, main_branch)
        }
        others = tuple(sorted(f for f in maintained if not _ancestor(project, f, fork)))
        return Fork(fork, maintenance=False, others=others, branch=main_branch)
    if not git(project, "rev-parse", "-q", "--verify", "HEAD"):
        return None
    preview = project.config.preview
    if preview and not fork:
        msg = (
            f"xcraft.toml declares the preview {preview}, but {main_branch} isn't fetched, or without the history it "
            "shares with the checkout, so its builds can't be numbered after its: fetch it"
        )
        raise BranchError(msg)
    if not (tip := {**maintenance(project), **previews(project)}.get(line)):
        msg = f"{line}, the line of xcraft.toml, isn't fetched, so its builds can't be numbered: fetch it"
        raise BranchError(msg)
    if not (forked := git(project, "merge-base", tip, *checkout)):
        msg = f"the checkout shares no history with {line}, the line of xcraft.toml, so its builds can't be numbered"
        raise BranchError(msg)
    return Fork(forked, maintenance=not preview, branch=line, preview=preview)


def _public(project: Project) -> dict[str, str]:
    """Return the commits of the branches of origin whose history is public, see PUBLIC, by name, as last fetched: not
    the local ones, nor the tags, which anyone may make, like a maintenance branch lifting an embargo before its push.
    """
    listed = _output(project, "for-each-ref", "--format=%(refname:lstrip=3) %(objectname)", "refs/remotes/origin/")
    return {n: c for line in listed.splitlines() for n, c in [line.split()] if re.fullmatch(PUBLIC, n)}


def _under_embargo(project: Project) -> bool:
    """Return whether the history the public branches don't have, see _public(), has a commit of an embargo branch, or
    one declaring an embargo, even renamed or lifted since. Raise a BranchError when the history fetched cannot tell:
    when a commit the checkout descends from, see heads(), shares no history with the main or a version branch of
    origin, when a shallow boundary hides history out of the public one, or when git fails.
    """
    public, checkout = _public(project), heads(project)
    bases = [c for n, c in public.items() if not n.startswith(("maint/", "stage/"))]
    if not all(any(git(project, "merge-base", b, c) for b in bases) for c in checkout):
        msg = "the checkout shares no history with the main or a version branch of origin"
        raise BranchError(msg)

    def unpublished(*commits: str, path: str | None = None) -> set[str]:
        args = ["--full-history", "--", path] if path else []  # both sides of a merge
        return set(_output(project, "rev-list", *commits, "--not", *public.values(), *args).split())

    private = unpublished(*checkout)
    shallow = Path(project.root, _output(project, "rev-parse", "--git-path", "shallow"))
    if shallow.is_file() and set(shallow.read_text().split()) & private:
        msg = "a shallow boundary hides history the public branches don't have"
        raise BranchError(msg)
    # those of all the remotes, and the local ones, which may have more commits
    refs = [f"{r}/{PREFIXES['embargo']}*" for r in ("refs/heads", "refs/remotes/*")]
    if (tips := _output(project, "for-each-ref", "--format=%(objectname)", *refs).split()) and private & unpublished(
        *tips
    ):
        return True
    return any(config_at(project, c).get("embargo") is not None for c in unpublished(*checkout, path="xcraft.toml"))


def embargoed(project: Project) -> bool | None:
    """Return whether the checkout is under embargo, its builds going to the private storage only: when xcraft.toml
    declares an embargo, or when its history tells it, see _under_embargo(). None when that history cannot tell.
    """
    if project.config.embargo is not None:
        return True
    if not git(project, "rev-parse", "-q", "--verify", "HEAD"):
        return False  # nothing committed yet
    try:
        return _under_embargo(project)
    except BranchError:
        return None


def _merging(project: Project) -> list[str]:
    """Return the other parents of a merge in progress: all those of git's, an octopus merge too, in the worktree of the
    checkout, and those of the working copy of jj, which git does not have.
    """
    found = []
    if git(project, "rev-parse", "--git-dir") is not None:  # out of git, none
        path = Path(project.root, _output(project, "rev-parse", "--git-path", "MERGE_HEAD"))
        found = path.read_text().split() if path.is_file() else []
    jj = (_jj(project, "@", 'parents.map(|c| c.commit_id()).join(" ")') or "").split()[1:]
    return [*found, *jj]


def heads(project: Project) -> list[str]:
    """Return the commits the checkout descends from: HEAD, and the other parents of a merge in progress, see
    _merging().
    """
    return ["HEAD", *_merging(project)]


def merged(project: Project) -> list[str]:
    """Return the commits of official branches the checkout merges, see _merging()."""
    return [c for c in _merging(project) if owner(project, c)]


def merged_main(project: Project, fork: str, *, preview: bool = False) -> list[str]:
    """Return the commit of the main branch the checkout merged since `fork`, its fork point with a preview or a
    maintenance branch, or none: its builds come before those of the checkout, as those of the commits it merges. On a
    `preview`, it is the last one the checkout merged, before the fork point too: the builds of the preview are numbered
    after its, even those of the fork point, at the tip of the preview.
    """
    found = (main := _main(project)) and git(project, "merge-base", main, *heads(project))
    return [found] if found and (preview or not _ancestor(project, found, fork)) else []


def preview(project: Project) -> str | None:
    """Return the preview line the checkout is on, or forks from, or None."""
    return fork.preview if (fork := fork_point(project)) else None


def fork_branch(project: Project) -> str | None:
    """Return the official branch the current one forks from, or None out of git, or without the main branch."""
    return fork.branch if (fork := fork_point(project)) else None


def official(project: Project) -> bool:
    """Return whether the current commit is one of an official branch, whose build IDs are those of final builds."""
    return bool(head := git(project, "rev-parse", "-q", "--verify", "HEAD")) and owner(project, head) is not None
