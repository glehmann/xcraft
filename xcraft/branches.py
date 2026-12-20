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
    """The latest commit of the official branch the checkout has, see _accepted(): its build IDs are final ones."""
    maintenance: bool
    """Whether it is a commit of a maintenance branch, rather than of the main branch."""
    branch: str = ""
    """The branch it is a commit of: the main one, or the one xcraft.toml declares."""
    preview: str | None = None


def git(project: Project, *args: str) -> str | None:
    """Return the stripped output of git in the project, None when it fails."""
    result = process.run(["git", "-C", str(project.root), *args], check=False, capture=True)
    return result.stdout.strip() if result.returncode == 0 else None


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


def main_tip(project: Project, branch: str | None = None) -> str | None:
    """Return the commit of the main branch, or `branch`, origin's as last fetched, or else the local one: never a
    tag.
    """
    branch = branch or project.config.main_branch
    refs = (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}")
    return next(filter(None, (git(project, "rev-parse", "-q", "--verify", f"{r}^{{commit}}") for r in refs)), None)


def _branches(project: Project, patterns: list[str]) -> dict[str, str]:
    """Return the commits of the branches of `patterns`, by name: the remote's, as last fetched, or else the local
    ones.
    """
    named = [f"refs/{p}/{pattern}" for pattern in patterns for p in ("heads", "remotes/origin")]
    found: dict[str, str] = {}
    for line in (git(project, "for-each-ref", "--format=%(refname) %(objectname)", *named) or "").splitlines():
        ref, commit = line.split()
        found[ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/")] = commit
    return found


def maintenance(project: Project) -> dict[str, str]:
    """Return the commits of the maintenance and embargo branches, by name, see _branches()."""
    return _branches(project, [f"{PREFIXES['maintenance']}*", f"{PREFIXES['embargo']}*"])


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


def file_at(project: Project, commit: str, name: str) -> str | None:
    """Return the text of the file `name` of the project at `commit`, None when it has none. Raise a BranchError when
    git cannot read it, like a blob missing from a partial clone.
    """
    if (text := git(project, "show", f"{commit}:./{name}")) is None and _output(project, "ls-tree", commit, "--", name):
        msg = f"the {name} of {commit[:12]} can't be read: fetch it"
        raise BranchError(msg)
    return text


def config_at(project: Project, commit: str) -> dict[str, object]:
    """Return the settings of the xcraft.toml of the project at `commit`, empty when it has none, or an invalid one,
    see file_at().
    """
    if (text := file_at(project, commit, "xcraft.toml")) is None:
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


def _targets() -> tuple[str, str, str]:
    """Return the branches the checkout goes to, as CI or git name them, or empty: the target of a pull request in
    GitHub Actions, the branch pushed there, and the remote branch in a pre-push hook of git.
    """
    pushed = os.environ.get("GITHUB_REF_NAME", "") if os.environ.get("GITHUB_REF_TYPE") == "branch" else ""
    remote = os.environ.get("PRE_COMMIT_REMOTE_BRANCH", "").removeprefix("refs/heads/")
    return os.environ.get("GITHUB_BASE_REF", ""), pushed, remote


def destination(project: Project) -> str | None:
    """Return the official branch the checkout goes to: in GitHub Actions, the target of the pull request, or the branch
    pushed; in a pre-push hook of git, the remote branch; None when unknown, or when it goes to another branch, like the
    branch of a pull request. The branches of the checkout tell nothing: the commit of `jj new master preview/qcow2`
    may go to either.
    """
    if explicit := next(filter(None, _targets()), None):
        return explicit if expected(project, explicit) is not None else None
    return None


def tip(project: Project, branch: str) -> str | None:
    """Return the commit of the official `branch`, the remote's as last fetched, or else the local one, or None."""
    if branch == project.config.main_branch:
        return main_tip(project)
    return {**maintenance(project), **previews(project)}.get(branch)


_chains: dict[tuple[str, str], frozenset[str]] = {}


def _chain(project: Project, commit: str) -> frozenset[str]:
    """Return the commits of the first-parent chain of `commit`, read once."""
    if (str(project.root), commit) not in _chains:
        chain = git(project, "rev-list", "--first-parent", commit) or ""
        _chains[str(project.root), commit] = frozenset(chain.split())
    return _chains[str(project.root), commit]


def on_first_parent(project: Project, commit: str, tip: str) -> bool:
    """Return whether `commit` is on the first-parent chain of `tip`, as the history fetched has it."""
    return commit in _chain(project, tip)


def owner(project: Project, commit: str) -> str | None:
    """Return the official branch whose first-parent chain brought `commit`: the main branch, else a maintenance or
    embargo branch, else a preview; None for no official branch.
    """
    if (main := main_tip(project)) and commit in _chain(project, main):
        return project.config.main_branch
    lines = {**maintenance(project), **previews(project)}
    return next((name for name, c in lines.items() if commit in _chain(project, c)), None)


def in_official(project: Project, entry: str, path: str | None = None, *, preview: bool = False) -> bool:
    """Return whether a spec of an official branch, see owner(), or of a preview with `preview`, has the whole changelog
    `entry`, in the pathspec `path` only, if given: the same entry elsewhere tells nothing.
    """
    tips = (
        [*previews(project).values()]
        if preview
        else [c for c in [main_tip(project), *maintenance(project).values()] if c]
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


def _accepted(project: Project, tip: str, checkout: list[str]) -> str | None:
    """Return the latest commit of the first-parent chain of `tip` that the `checkout` commits have, or None: one the
    branch accepted, rather than one of a topic branch it merged, which the checkout may have too.
    """
    if not (bests := (git(project, "merge-base", "--all", tip, *checkout) or "").split()):
        return None
    chain = (git(project, "rev-list", "--first-parent", tip) or "").split()
    if found := next((c for c in bests if c in set(chain)), None):
        return found
    has = set((git(project, "rev-list", *bests) or "").split())
    return next((c for c in chain if c in has), None)


def promoted_stage() -> tuple[str, str] | None:
    """Return the release and the stage of the stage branch the checkout goes to, as CI or git name it, like ("9.0",
    "testing") for stage/9.0/testing, or None: its publication promotes its commit, selected on its line.
    """
    _, pushed, remote = _targets()
    release, _, stage = (pushed or remote).removeprefix("stage/").partition("/")
    return (release, stage) if re.fullmatch(r"stage/[^/]+/[^/]+", pushed or remote) else None


def pushed_commit() -> str | None:
    """Return the commit pushed, as CI or the pre-push hook of git give it, or None."""
    if os.environ.get("GITHUB_REF_TYPE") == "branch" and (sha := os.environ.get("GITHUB_SHA")):
        return sha
    return os.environ.get("PRE_COMMIT_TO_REF") if os.environ.get("PRE_COMMIT_REMOTE_BRANCH") else None


def _official(main_branch: str) -> bool:
    """Return whether the checkout goes to `main_branch` and its build IDs must be checked: in a pull request, or
    pushed to it, or with $XCRAFT_PREVIOUS and no other destination. A push to a topic branch checks nothing.
    """
    pr, pushed, remote = _targets()
    target = pushed or remote
    return bool(pr) or target == main_branch or (not target and bool(os.environ.get("XCRAFT_PREVIOUS")))


def fork_point(project: Project) -> Fork | None:
    """Return the fork point of the current branch with the official branch of its line, which xcraft.toml declares, or
    None out of git: the latest commit of its first-parent chain the checkout has, with a merge in progress, or a
    working copy of jj merging, too, see heads(). Raise a BranchError when the history fetched cannot tell it, rather
    than number the builds as on another line: without the branch of the line, or for a preview, without the main
    branch, whose builds those of a preview are numbered after.
    """
    checkout, main_branch = heads(project), project.config.main_branch
    fork = (main := main_tip(project)) and _accepted(project, main, checkout)
    if not (line := declared(project)):
        if not fork and git(project, "rev-parse", "-q", "--verify", "HEAD") and _official(main_branch):
            msg = (
                f"{main_branch} isn't fetched, or shares no history with the checkout, so the build IDs going to an "
                "official branch can't be checked: fetch it"
            )
            raise BranchError(msg)
        return Fork(fork, maintenance=False, branch=main_branch) if fork else None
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
    if not (forked := _accepted(project, tip, checkout)):
        msg = f"the checkout shares no history with {line}, the line of xcraft.toml, so its builds can't be numbered"
        raise BranchError(msg)
    return Fork(forked, maintenance=not preview, branch=line, preview=preview)


def _started(project: Project) -> str | None:
    """Return the commit the line of the checkout starts from: the first parent of the first commit on the first-parent
    chain of HEAD declaring it, which xcraft branch makes, or which lifts an embargo; on the main branch, naming it,
    like a version branch. None without such a commit, like on master.
    """
    kind, name = next(iter(declarations(project).items()), ("main_branch", project.config.main_branch))
    default = type(project.config).model_fields["main_branch"].default if kind == "main_branch" else None
    for c in (git(project, "rev-list", "--first-parent", "HEAD", "--", "xcraft.toml") or "").split():
        if config_at(project, c).get(kind, default) != name or not (
            parent := git(project, "rev-parse", "-q", "--verify", f"{c}^")
        ):
            return None
        if config_at(project, parent).get(kind, default) != name:
            return parent
    return None


def _descended(project: Project, commit: str, what: str) -> str:
    """Return `commit`, checking that the checkout descends from it, `what`. Raise a BranchError otherwise."""
    if not any(_ancestor(project, commit, h) for h in heads(project)):
        msg = f"the checkout doesn't descend from {what}: merge it"
        raise BranchError(msg)
    return commit


def _new_line(project: Project, fork: Fork, branch: str) -> str:
    """Return the commit a new official `branch` is numbered from: for a preview, the tip of the main branch, as last
    fetched, which the checkout descends from; for another line, the commit it starts from, see _started(). Raise a
    BranchError without it.
    """
    if fork.preview and (main := main_tip(project)):
        return _descended(project, main, f"{project.config.main_branch}, which a new preview starts from")
    if not (started := _started(project)):
        msg = f"{branch} is a new branch, but the checkout has no commit its line starts from to number it from"
        raise BranchError(msg)
    return started


def displaced(project: Project, fork: Fork) -> str | None:
    """Return the tip of the official branch of the line that a push replaces without descending from it, an
    exceptional rewrite, see buildid.check_rewrite(): the branch before the push, $XCRAFT_PREVIOUS, or in a pre-push
    hook, the remote branch as last fetched. None for any other change: a pull request must descend from its target,
    and a topic branch is rewritten freely. Raise a BranchError when the branch before the push isn't fetched.
    """
    pr, pushed, remote = _targets()
    before = os.environ.get("XCRAFT_PREVIOUS", "")
    if pr or ((target := pushed or remote) and target != fork.branch):
        return None
    if before.strip("0"):
        old = fetched(project, before, "the branch before the push")
    elif remote and not before:
        old = git(project, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{remote}^{{commit}}")
    else:
        return None
    return old if old and not _ancestor(project, old, "HEAD") else None


def fetched(project: Project, rev: str, what: str) -> str:
    """Return the commit of `rev`, `what`. Raise a BranchError when the checkout doesn't have it."""
    if not (found := git(project, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}")):
        msg = (
            f"{rev[:40]}, {what}, isn't fetched, so the builds can't be numbered from it: fetch the history of the "
            "branch"
        )
        raise BranchError(msg)
    return found


def numbered_from(project: Project, fork: Fork) -> str:
    """Return the accepted commit whose xcraft.builds the builds of the checkout are numbered from, see
    docs/build-numbering-design.md: for a pull request going to the branch of its line, its tip, which the checkout
    descends from; for a push to it, the branch before the push, $XCRAFT_PREVIOUS, or for a new branch, which
    $XCRAFT_PREVIOUS gives as zeros, the commit it starts from, see _new_line(); in a pre-push hook, the remote branch
    as last fetched, or that commit for a new one. $XCRAFT_PREVIOUS counts too without a destination, to check a push
    of several commits. Otherwise, like a scheduled build of the branch, or going to another branch, the fork point,
    see fork_point(): the tip of the branch the checkout is, as fetched, has its accepted build IDs. Raise a
    BranchError when the commit is missing, or the checkout doesn't descend from it.
    """
    pr, pushed, remote = _targets()
    before = os.environ.get("XCRAFT_PREVIOUS", "")
    if (target := pr or pushed or remote) and target != fork.branch:
        return fork.commit
    if pr:
        if not (found := tip(project, pr)):
            msg = f"{pr}, which the pull request goes to, isn't fetched, so its build IDs can't be checked: fetch it"
            raise BranchError(msg)
        return _descended(project, found, pr)
    if before.strip("0"):
        return before_push(project, before)
    if before:
        return _new_line(project, fork, pushed or fork.branch)
    if remote:
        found = git(project, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{remote}^{{commit}}")
        return _descended(project, found, remote) if found else _new_line(project, fork, remote)
    return fork.commit


def before_push(project: Project, before: str) -> str:
    """Return the commit of the branch before a push, `before`, from $XCRAFT_PREVIOUS. Raise a BranchError when it
    isn't fetched, or the checkout doesn't descend from it: a push moves an official branch forward.
    """
    found = fetched(project, before, "the branch before the push")
    if not _ancestor(project, found, "HEAD"):
        msg = f"the checkout doesn't descend from {before[:12]}, the branch before the push: a push moves it forward"
        raise BranchError(msg)
    return found


def incorporated(project: Project, fork: Fork, numbered: str) -> list[str]:
    """Return the accepted commits of other lines whose build IDs and history the checkout incorporates, besides those
    of `numbered`, see numbered_from(): on a preview, the tip of the main branch, as last fetched, when the checkout
    descends from it, a merge in progress too, and `numbered` doesn't yet. Neither an older commit of the main branch,
    nor one of a topic branch it merged, counts: their build IDs were never accepted as the main branch's tip.
    """
    return [main] if fork.preview and (main := main_tip(project)) and incorporates(project, main, numbered) else []


def incorporates(project: Project, commit: str, numbered: str) -> bool:
    """Return whether the checkout newly incorporates `commit`: descends from it, through any parent, a merge in
    progress too, while `numbered`, the commit it is numbered from, doesn't.
    """
    return not _ancestor(project, commit, numbered) and has(project, commit)


def has(project: Project, commit: str) -> bool:
    """Return whether the checkout descends from `commit`, through any parent, a merge in progress too."""
    return any(_ancestor(project, commit, h) for h in heads(project))


def merges_other_lines(project: Project, fork: Fork, numbered: str) -> bool:
    """Return whether the checkout brings commits of another line, which `numbered` doesn't have: work a release may
    have numbered. On the main branch, those whose xcraft.toml declares a maintenance or embargo line, even once its
    branch is deleted; on a maintenance or embargo line, those that don't descend from the commit declaring it, see
    _declaring(), like those of the main branch, or of an older line of the same name. A commit whose xcraft.toml can't
    be read, or a line without its declaring commit, counts. Offline, and once for the same commits.
    """
    checkout = tuple(_output(project, "rev-parse", *heads(project)).split())
    declaring = _declaring(project) if fork.maintenance else ""
    if (key := (str(project.root), numbered, checkout, declaring)) not in _brought:
        commits = _output(project, "rev-list", *checkout, f"^{numbered}").split()
        if not fork.maintenance:
            _brought[key] = _declare_lines(project, commits)
        elif not declaring:
            _brought[key] = True
        else:
            within = {
                c
                for h in checkout
                for c in _output(project, "rev-list", "--ancestry-path", f"{declaring}..{h}").split()
            }
            _brought[key] = bool(set(commits) - within - {declaring})
    return _brought[key]


_brought: dict[tuple[str, str, tuple[str, ...], str | None], bool] = {}
"""Whether the checkout brings commits of other lines, see merges_other_lines(), by project, commits and line."""


def _declaring(project: Project) -> str | None:
    """Return the commit declaring the maintenance or embargo line of the checkout on the first-parent chain of HEAD,
    which xcraft branch makes: that of the embargo of a line lifting it. None without one.
    """
    name = next(iter(declarations(project).values()), None)

    def declares(commit: str) -> bool:
        return name in (config_at(project, commit).get("maintenance"), config_at(project, commit).get("embargo"))

    for c in (git(project, "rev-list", "--first-parent", "HEAD", "--", "xcraft.toml") or "").split():
        if not declares(c):
            return None
        if not (parent := git(project, "rev-parse", "-q", "--verify", f"{c}^")) or not declares(parent):
            return c
    return None


def _declare_lines(project: Project, commits: list[str]) -> bool:
    """Return whether one of `commits` has an xcraft.toml declaring a maintenance or embargo line, or one that can't
    be read.
    """
    if not commits:
        return False
    path = _output(project, "rev-parse", "--show-prefix") + "xcraft.toml"
    found = process.run(
        ["git", "-C", str(project.root), "cat-file", "--batch-check=%(objectname)"],
        capture=True,
        input="".join(f"{c}:{path}\n" for c in commits),
    )
    # one object by commit, or "<commit>:<path> missing" for those without xcraft.toml
    for blob in {line for line in found.stdout.splitlines() if " " not in line}:
        try:
            config = _SETTINGS.validate_python(tomllib.loads(_output(project, "cat-file", "blob", blob)))
        except (tomllib.TOMLDecodeError, BranchError, UnicodeDecodeError, ValueError):
            return True
        if config.get("maintenance") is not None or config.get("embargo") is not None:
            return True
    return False


def pushed_to_line(project: Project, fork: Fork) -> bool | None:
    """Return whether the checkout goes to the official branch of its line by a push, in CI or a pre-push hook: True
    for a new branch, which $XCRAFT_PREVIOUS gives as zeros, or which origin doesn't have, False for one that exists,
    and None otherwise, like in a pull request.
    """
    pr, pushed, remote = _targets()
    if pr or not (pushed or remote) or (pushed or remote) != fork.branch:
        return None
    if before := os.environ.get("XCRAFT_PREVIOUS", ""):
        return not before.strip("0")
    return bool(remote) and not git(project, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{remote}^{{commit}}")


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


def preview(project: Project) -> str | None:
    """Return the preview line the checkout is on, or forks from, or None."""
    return fork.preview if (fork := fork_point(project)) else None


def fork_branch(project: Project) -> str | None:
    """Return the official branch the current one forks from, or None out of git, or without the main branch."""
    return fork.branch if (fork := fork_point(project)) else None


def official(project: Project) -> bool:
    """Return whether the current commit is one of an official branch, whose build IDs are those of final builds."""
    return bool(head := git(project, "rev-parse", "-q", "--verify", "HEAD")) and owner(project, head) is not None
