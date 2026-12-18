"""Find the official fork point for build numbering in git or jj: main, maintenance, release tags or previews.
Embargo branches use private storage only. See docs/embargo-design.md and docs/preview-design.md.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from xcraft import process
from xcraft.display import warn

if TYPE_CHECKING:
    from xcraft.project import Project


PREVIEW_NAME = r"^[a-z]+((0|[1-9][0-9]*)[a-z]+)*(0|[1-9][0-9]*)?$"
"""The names of the previews: rpm compares the punctuation of a release as a separator, and sorts the digits of the .0
before a name above the letters of the dist tag only for a name starting with a letter. It compares the digits as a
number too, so a name has no leading zeros, which would sort it like another one: qcow02 like qcow2."""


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
    """The branch it is a commit of: the main one, a maintenance one, a release tag, or a preview."""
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
    if not (patterns or refs):
        return {}
    named = [*(f"refs/{p}/{pattern}" for pattern in patterns for p in ("heads", "remotes/origin")), *refs]
    found: dict[str, str] = {}
    listed = git(project, "for-each-ref", "--format=%(refname) %(*objectname) %(objectname)", *named)
    for line in (listed or "").splitlines():
        ref, commit = line.split()[:2]  # the commit of an annotated tag, else of the ref
        found[ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/")] = commit
    return found


def maintenance(project: Project) -> dict[str, str]:
    """Return the commits of the maintenance branches, and of the release tags, by name, see _branches()."""
    return _branches(project, project.config.maintenance_branches, _RELEASE_TAGS)


def previews(project: Project) -> dict[str, str]:
    """Return the commits of the previews, by name, see _branches()."""
    return _branches(project, project.config.preview_branches)


def declared_preview(project: Project) -> str | None:
    """Return the branch of the preview xcraft.toml declares, like preview/qcow2, or None."""
    preview = project.config.preview
    return project.config.preview_branches[0].replace("*", preview) if preview else None


def destination(project: Project) -> str | None:
    """Return the official branch the checkout goes to: in GitHub Actions, the target of the pull request, or the branch
    pushed; in a pre-push hook of git, the remote branch; or else the only official branch the checkout is on, see
    _current(); None when unknown, or when it goes to another branch, like the branch of a pull request.
    """
    patterns = [*project.config.maintenance_branches, *project.config.preview_branches]

    def listed(name: str) -> bool:
        return name == project.config.main_branch or any(fnmatch.fnmatchcase(name, p) for p in patterns)

    pushed = os.environ.get("GITHUB_REF_NAME") if os.environ.get("GITHUB_REF_TYPE") == "branch" else None
    remote = os.environ.get("PRE_COMMIT_REMOTE_BRANCH", "").removeprefix("refs/heads/")
    if explicit := os.environ.get("GITHUB_BASE_REF") or pushed or remote:
        return explicit if listed(explicit) else None
    current = [b for b in _current(project) if listed(b)]
    return current[0] if len(current) == 1 else None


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


def _current(project: Project) -> list[str]:
    """Return the branches the checkout is on: with jj, the nearest bookmarks of the official branches on its working
    copy or its closest ancestors, like jj new maint/9.0 makes; or else git's.
    """
    names = [f"exact:{json.dumps(project.config.main_branch)}"]
    patterns = [*project.config.maintenance_branches, *project.config.preview_branches]
    names += [f"glob:{json.dumps(pattern)}" for pattern in patterns]
    revset = f"heads(::@ & ({' | '.join(f'bookmarks({n})' for n in names)}))"
    if (found := _jj(project, revset, 'local_bookmarks.map(|b| b.name()).join(" ") ++ " "')) is not None:
        return found.split()
    return list(filter(None, [git(project, "symbolic-ref", "-q", "--short", "HEAD")]))


target: str | None = None
"""The branch the builds are numbered against, given by --maintenance, like the target of a pull request in CI, rather
than told by the fork points."""


def named(project: Project, branches: dict[str, str] | None = None) -> str | None:
    """Return the branch the builds are numbered against when one is named: by `target`, $XCRAFT_MAINTENANCE, or the
    current one, when it is a maintenance one or a preview; None to tell it by the fork points.
    """
    if name := target or os.environ.get("XCRAFT_MAINTENANCE"):
        return name
    branches = {**maintenance(project), **previews(project)} if branches is None else branches
    return next((b for b in _current(project) if b in branches and not b.startswith(_RELEASE_TAGS)), None)


def _declared_line(project: Project, declared: str) -> dict[str, str]:
    """Return the commit of the branch of the preview xcraft.toml declares, by name, or raise when it isn't fetched."""
    if not (line := previews(project).get(declared)):
        msg = f"{declared}, the preview of xcraft.toml, isn't fetched, so its builds can't be numbered: fetch it"
        raise BranchError(msg)
    return {declared: line}


def fork_point(project: Project) -> Fork | None:
    """Return the fork point of the current branch, if any: with the main branch, or with a maintenance branch when that
    is the most recent fork point, which descends from the others, or else raise a BranchError; with a merge in
    progress, or a working copy of jj merging, where the merge forks from them, see heads(). The tip of a maintenance
    branch without commits of its own yet is one of its commits, but while the main branch is there too. The preview of
    xcraft.toml, or else a named branch, see named(), gives the fork point instead. Without the main branch, or the
    history it shares with the checkout, it raises a BranchError in a git repository declaring a preview, whose builds
    would get the numbers of the main branch.
    """
    checkout = heads(project)
    if not (main := _main(project)) or not (fork := git(project, "merge-base", main, *checkout)):
        if (preview := project.config.preview) and git(project, "rev-parse", "-q", "--verify", "HEAD"):
            msg = (
                f"xcraft.toml declares the preview {preview}, but {project.config.main_branch} isn't fetched, or "
                "without the history it shares with the checkout, so its builds can't be numbered after its: fetch it"
            )
            raise BranchError(msg)
        return None
    declared = declared_preview(project)
    lines = _declared_line(project, declared) if declared else {}
    branches = {**maintenance(project), **lines}

    def of(commit: str, branch: str) -> Fork:
        preview = branch in lines
        return Fork(commit, maintenance=not preview, branch=branch, preview=project.config.preview if preview else None)

    name = declared or named(project, branches)
    if name and name != project.config.main_branch:
        if name not in branches or name.startswith(_RELEASE_TAGS):
            msg = (
                f"{name} isn't a maintenance branch fetched, of {', '.join(project.config.maintenance_branches)}, nor "
                "the preview of xcraft.toml, so the builds can't be numbered against it"
            )
            raise BranchError(msg)
        return of(git(project, "merge-base", branches[name], *checkout) or fork, name)
    maintained: dict[str, set[str]] = {}
    for ref, c in branches.items():
        if (f := git(project, "merge-base", c, *checkout)) and (
            owner(project, f) not in (None, project.config.main_branch)
            or (f == c and c != main and not ref.startswith(_RELEASE_TAGS))
        ):
            maintained.setdefault(f, set()).add(ref)
    if not name and (after := [f for f in maintained if _ancestor(project, fork, f)]):
        latest = [f for f in after if not any(f != g and _ancestor(project, f, g) for g in after)]
        if len(latest) > 1:
            names = ", ".join(sorted(min(maintained[f]) for f in latest))
            msg = (
                f"the checkout forks from several maintenance branches, {names}, so the one to number the builds "
                "against is unknown: give it with --maintenance"
            )
            raise BranchError(msg)
        forked = latest[0]
        refs = sorted(maintained[forked], key=lambda ref: (ref.startswith(_RELEASE_TAGS), ref))  # branches first
        return of(forked, refs[0])
    return Fork(
        fork,
        maintenance=False,
        others=tuple(sorted(f for f in maintained if not _ancestor(project, f, fork))),
        branch=project.config.main_branch,
    )


def _embargoes(project: Project, name: str) -> bool:
    patterns = project.config.embargo_branches
    return any(fnmatch.fnmatchcase(name, p) or name.startswith(f"{p.rstrip('/')}/") for p in patterns)


def embargoed(project: Project) -> bool | None:
    """Return whether the checkout is under embargo, its builds going to the private storage only: on or targeting an
    embargo branch, with commits of one that no other official branch has, or forking from the tip of one, but on
    another official branch. None when the history fetched cannot tell.
    """
    if not project.config.embargo_branches:
        return False
    current = _current(project)
    if any(_embargoes(project, name) for name in (*current, target, os.environ.get("XCRAFT_MAINTENANCE")) if name):
        return True
    main = _main(project)
    public = {name: c for name, c in maintenance(project).items() if not _embargoes(project, name)}
    public |= {project.config.main_branch: main} if main else {}
    # with jj, the parents of its working copy too, of which git has the first one only
    merged = [git(project, "rev-parse", "-q", "--verify", "MERGE_HEAD"), _jj(project, "@", "commit_id")]
    heads = ["HEAD", *filter(None, merged)]
    forks = {
        f
        for name, c in public.items()
        if not name.startswith(_RELEASE_TAGS) and (f := git(project, "merge-base", c, *heads))
    }
    if not forks:
        return None
    # those of all the remotes, and the local ones, which may have more commits
    refs = [f"{r}/{p}" for p in project.config.embargo_branches for r in ("refs/heads", "refs/remotes/*")]
    tips = (git(project, "for-each-ref", "--format=%(objectname)", *refs) or "").split()

    def unpublished(*commits: str) -> set[str]:
        return set((git(project, "rev-list", *commits, "--not", *public.values()) or "").split())

    if tips and unpublished(*heads) & unpublished(*tips):
        return True
    if any(name in public for name in current):
        return False
    return any(tip != main and tip in forks and all(_ancestor(project, f, tip) for f in forks) for tip in tips)


def heads(project: Project) -> list[str]:
    """Return the commits the checkout descends from: HEAD, and the other parents of a merge in progress, git's, or of
    the working copy of jj, which git does not have.
    """
    jj = (_jj(project, "@", 'parents.map(|c| c.commit_id()).join(" ")') or "").split()[1:]
    return ["HEAD", *filter(None, [git(project, "rev-parse", "-q", "--verify", "MERGE_HEAD"), *jj])]


def merged(project: Project) -> list[str]:
    """Return the commits of official branches the checkout merges: the other parents of a merge in progress, git's, or
    of the working copy of jj, which git does not have.
    """
    jj = (_jj(project, "@", 'parents.map(|c| c.commit_id()).join(" ")') or "").split()[1:]
    return [c for c in [git(project, "rev-parse", "-q", "--verify", "MERGE_HEAD"), *jj] if c and owner(project, c)]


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
