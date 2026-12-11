"""Branches: the official branches of the checkout, by git or jj, and where the current one forks from them.

The official branches are the main one, the maintenance ones, of maintenance_branches in xcraft.toml, and their
release tags; the embargo branches, of embargo_branches, are maintenance ones whose builds go to the private remote
storage only. The current branch is numbered against its fork point with them, see xcraft.builds.buildid and
docs/embargo-design.md.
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

if TYPE_CHECKING:
    from xcraft.project import Project


class BranchError(RuntimeError):
    """Raised when the branch the builds are numbered against is not a maintenance branch fetched, or is ambiguous."""


class Fork(NamedTuple):
    """The fork point of the current branch with an official one, see fork_point()."""

    commit: str
    maintenance: bool
    """Whether it is a commit of a maintenance branch, rather than of the main branch."""
    others: tuple[str, ...] = ()
    """The fork points with the maintenance branches the current branch merges, whose build IDs it may keep."""
    branch: str = ""
    """The branch it is a commit of: the main one, or a maintenance one, or a release tag."""


def git(project: Project, *args: str) -> str | None:
    """Return the stripped output of git in the project, None when it fails."""
    result = process.run(["git", "-C", str(project.root), *args], check=False, capture=True)
    return result.stdout.strip() if result.returncode == 0 else None


def _jj(project: Project, revset: str, template: str) -> str | None:
    """Return what jj prints of `revset` with `template`, when the checkout is one of jj, colocated with git: None
    otherwise. jj snapshots its working copy first.
    """
    if not (top := git(project, "rev-parse", "--show-toplevel")) or not (Path(top) / ".jj").is_dir():
        return None
    if not shutil.which("jj"):
        return None
    found = process.run(["jj", "-R", top, "log", "-r", revset, "--no-graph", "-T", template], check=False, capture=True)
    return found.stdout if found.returncode == 0 else None


def commit(project: Project) -> str | None:
    """Return the commit of the checkout, None out of a git repository: with jj, the commit of its working copy, which
    it snapshots, or its parent's while it is empty, as git sees it; with git, HEAD, as <commit>-dirty with changes.
    """
    if found := _jj(project, "@", 'commit_id ++ " " ++ empty ++ " " ++ parents.map(|c| c.commit_id()).join(" ")'):
        working, empty, *parents = found.split()
        return parents[0] if empty == "true" and len(parents) == 1 else working
    head = git(project, "rev-parse", "-q", "--verify", "HEAD")
    return head and (f"{head}-dirty" if git(project, "status", "--porcelain") else head)


def _main(project: Project) -> str | None:
    """Return the commit of the main branch: the remote's, as last fetched, or else the local one, if any."""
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


_chains: dict[tuple[str, str], frozenset[str]] = {}


def _chain(project: Project, commit: str) -> frozenset[str]:
    """Return the commits of the first-parent chain of `commit`, a commit id, read once."""
    if (str(project.root), commit) not in _chains:
        chain = git(project, "rev-list", "--first-parent", commit) or ""
        _chains[str(project.root), commit] = frozenset(chain.split())
    return _chains[str(project.root), commit]


def owner(project: Project, commit: str) -> str | None:
    """Return the official branch whose first-parent chain brought `commit`: the main branch, for its chain, else a
    maintenance branch, or a release tag, for the commits of its chain the main branch's does not have; None for the
    commits of no official branch.
    """
    if (main := _main(project)) and commit in _chain(project, main):
        return project.config.main_branch
    return next((name for name, c in maintenance(project).items() if commit in _chain(project, c)), None)


def in_official(project: Project, entry: str, path: str | None = None) -> bool:
    """Return whether a spec of an official branch has the changelog `entry`, whole, as another entry of the same
    author and day may have another message: one of the main branch, of a maintenance branch, or of a release tag,
    see owner(). Only the spec `path`, a pathspec of git, when given: the same entry in another package tells nothing.
    """
    tips = [c for c in [_main(project), *maintenance(project).values()] if c]
    header = entry.split("\n", 1)[0]
    found = git(project, "grep", "-l", "-F", "-e", header, *tips, "--", path or "*.spec") if tips and entry else None
    whole = re.compile(rf"^{re.escape(entry)}\s*(?:^\*|\Z)", re.MULTILINE)  # up to the next entry
    return any(whole.search(git(project, "show", spec) or "") for spec in (found or "").splitlines())


MERGE_DRIVER = "xcraft"
"""The merge driver of git which merges the specs with xcraft merge-spec, the files of `merge=xcraft` in
.gitattributes."""


def configure_merge_driver(project: Project) -> None:
    """Make git run xcraft merge-spec, the xcraft running, as the merge driver of the files of `merge=xcraft` in the
    .gitattributes of the project, when it has some: in the configuration of the clone, as git runs no command a
    committed file names.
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
    """Return the branches the checkout is on: with jj, the nearest bookmarks of the main and maintenance branches, on
    its working copy, or else on its closest ancestors, like `jj new maint/9.0` makes; or else git's, whose HEAD jj may
    leave on a branch, after jj git init.
    """
    names = [f"exact:{json.dumps(project.config.main_branch)}"]
    names += [f"glob:{json.dumps(pattern)}" for pattern in project.config.maintenance_branches]
    revset = f"heads(::@ & ({' | '.join(f'bookmarks({n})' for n in names)}))"
    if (found := _jj(project, revset, 'local_bookmarks.map(|b| b.name()).join(" ") ++ " "')) is not None:
        return found.split()
    return list(filter(None, [git(project, "symbolic-ref", "-q", "--short", "HEAD")]))


target: str | None = None
"""The branch the builds are numbered against, the main one or a maintenance one, given by --maintenance, like
the target of a pull request in CI, rather than told by the fork points: see fork_point()."""


def named(project: Project, branches: dict[str, str] | None = None) -> str | None:
    """Return the branch the builds are numbered against when one is named: by `target`, $XCRAFT_MAINTENANCE, or the
    current one, see _current(), when it is a maintenance one, of `branches` (see maintenance()); None to tell it by the
    fork points.
    """
    if name := target or os.environ.get("XCRAFT_MAINTENANCE"):
        return name
    branches = maintenance(project) if branches is None else branches
    return next((b for b in _current(project) if b in branches and not b.startswith(_RELEASE_TAGS)), None)


def fork_point(project: Project) -> Fork | None:
    """Return the fork point of the current branch, if any: where it forks from the main branch, or from a
    maintenance branch when that is the most recent of its fork points, which descends from the others, a BranchError
    being raised when none does; with a merge in progress, where the merge forks from them. The tip of a maintenance
    branch without commits of its own yet, like just made, at the release, is one of its commits, but while the main
    branch is there too.

    With a `target`, or $XCRAFT_MAINTENANCE, or else on a maintenance branch, see _current(), the fork point is that of
    the branch it names.
    """
    if not (main := _main(project)):
        return None
    heads = ["HEAD", *filter(None, [git(project, "rev-parse", "-q", "--verify", "MERGE_HEAD")])]
    if not (fork := git(project, "merge-base", main, *heads)):
        return None
    branches = maintenance(project)
    name = named(project, branches)
    if name and name != project.config.main_branch:
        if name not in branches or name.startswith(_RELEASE_TAGS):
            msg = (
                f"{name} isn't a maintenance branch fetched, of {', '.join(project.config.maintenance_branches)}, so "
                "the builds can't be numbered against it"
            )
            raise BranchError(msg)
        forked = git(project, "merge-base", branches[name], *heads) or fork
        return Fork(forked, maintenance=True, branch=name)
    maintained: dict[str, set[str]] = {}
    for ref, c in branches.items():
        if (f := git(project, "merge-base", c, *heads)) and (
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
        return Fork(forked, maintenance=True, branch=refs[0])
    return Fork(
        fork,
        maintenance=False,
        others=tuple(sorted(f for f in maintained if not _ancestor(project, f, fork))),
        branch=project.config.main_branch,
    )


def _embargoes(project: Project, name: str) -> bool:
    """Return whether `name` is the one of an embargo branch, fetched or not."""
    patterns = project.config.embargo_branches
    return any(fnmatch.fnmatchcase(name, p) or name.startswith(f"{p.rstrip('/')}/") for p in patterns)


def embargoed(project: Project) -> bool | None:
    """Return whether the checkout is under embargo, its builds going to the private remote storage only, whatever they
    are numbered against: on an embargo branch, or with one as `target`, or $XCRAFT_MAINTENANCE; with commits of one
    which no other official branch, nor release tag, has; or forking from the tip of one without commits of its own yet,
    but the tip of the main branch, or on another official branch. None when the history fetched cannot tell: without a
    fork point with an official branch under no embargo.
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


def merged(project: Project) -> list[str]:
    """Return the commits of official branches the checkout merges, see owner(): the other parents of a merge in
    progress, git's, or those of the working copy of jj, which git does not have.
    """
    jj = (_jj(project, "@", 'parents.map(|c| c.commit_id()).join(" ")') or "").split()[1:]
    return [c for c in [git(project, "rev-parse", "-q", "--verify", "MERGE_HEAD"), *jj] if c and owner(project, c)]


def fork_branch(project: Project) -> str | None:
    """Return the official branch the current one forks from, see fork_point(): None out of a git repository, or
    without the main branch.
    """
    return fork.branch if (fork := fork_point(project)) else None


def official(project: Project) -> bool:
    """Return whether the current commit is one of an official branch, whose build IDs are those of final builds: of
    the main branch, or of a maintenance one.
    """
    return bool(head := git(project, "rev-parse", "-q", "--verify", "HEAD")) and owner(project, head) is not None
