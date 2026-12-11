"""Packages built from their source trees, the git trees of their projects, as they are, for the development builds:
see xcraft link, and Linking a package to its source tree in docs/builds.md.

A package linked to its source tree keeps its spec, but its build tree: its main archive is the tree, its patches are
those of the tree, and its %prep keeps the directory of its sources, the one of its %setup, from one build to the next,
synchronized with the tree, rather than unpacked again: the builds of a tree are incremental, like a build in it. Its
version and release are those of the spec: its development builds upgrade the hosts, as those of any change.

The links are a setting of the checkout, in .xcraft/, never in git: the final builds, publish and push refuse them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pydantic import TypeAdapter

from xcraft import process
from xcraft.buildenv.container import BUILDENV
from xcraft.display import messages
from xcraft.project import write_atomically

if TYPE_CHECKING:
    from threading import Event

    from xcraft.project import Project

ARCHIVE = "xcraft-tree.tar"
"""The main archive of a package linked to its source tree, in its SOURCES/: the tree, as git archive makes it."""
SYNC = "sync.py"
"""The script of BUILDENV synchronizing the directory of the sources with the archive before rpmbuild, out of the
root, on the directories %prep names, see _setup()."""
PUSHED = "refs/xcraft/tree"
"""The ref of the commit of a source tree in the bare repository of a builder it is pushed to, see push()."""
REQUEST = "xcraft-request"
"""The file of that repository by which the builder asks the machine of the tree to push it as it is now, see
pushed_again(): renamed REQUEST.taken once seen there, removed once pushed, with the error in REQUEST.error, if any."""
_PUSH_TIMEOUT = 300
FORMAT = 4
"""The version of how a tree is staged, in the keys of its builds: changed with it, to build them again."""
_TREES = TypeAdapter(dict[str, str])
_SECTION = re.compile(
    r"^%(build|install|check|clean|files|changelog|package|description|pre|post|preun|postun|pretrans|posttrans"
    r"|trigger\w*|filetrigger\w*|transfiletrigger\w*|verifyscript|generate_buildrequires|conf|sourcelist|patchlist)\b"
)


class LinkError(RuntimeError):
    """Raised when a package cannot be linked to a source tree."""


def _path(project: Project) -> Path:
    return project.state / "links.json"


def links(project: Project) -> dict[str, Path]:
    """Return the source trees the packages are linked to, by package."""
    path = _path(project)
    return {name: Path(tree) for name, tree in _TREES.validate_json(path.read_bytes()).items()} if path.exists() else {}


def save(project: Project, linked: dict[str, Path]) -> None:
    """Make `linked` the source trees the packages are linked to, by package."""
    if not linked:
        _path(project).unlink(missing_ok=True)
        return
    project.state.mkdir(exist_ok=True)
    text = _TREES.dump_json({name: str(tree) for name, tree in sorted(linked.items())}, indent=1).decode()
    write_atomically(_path(project), f"{text}\n")


def show(project: Project) -> None:
    """Show the source trees the packages are linked to, if any, on stderr: a setting nobody should forget."""
    if linked := links(project):
        messages.print(f"[yellow]linked[/]: {', '.join(f'{n} to {t}' for n, t in linked.items())}")


def check_none(project: Project, what: str) -> None:
    """Raise unless no package is linked to its source tree: `what` takes the packages as they are in git only."""
    if linked := links(project):
        msg = (
            f"packages are linked to their source trees, {', '.join(linked)}, so they can't be used for {what}: run "
            "xcraft unlink first"
        )
        raise LinkError(msg)


def _git(tree: Path, *args: str, env: dict[str, str] | None = None) -> str:
    try:
        return process.run(["git", "-C", str(tree), *args], capture=True, env=env).stdout.strip()
    except subprocess.CalledProcessError as e:
        msg = f"{tree}: git {' '.join(args)}: {e.stderr.strip()}"
        raise LinkError(msg) from None
    except OSError as e:
        msg = f"{tree}: git {' '.join(args)}: {e}"
        raise LinkError(msg) from None


class SourceTree(NamedTuple):
    """The state of a source tree, as its builds get it."""

    path: Path
    commit: str
    """The commit git archive makes the archive of: HEAD, or a commit of the files of the tree on top of it."""
    describe: str
    """What git describe says of HEAD, for the messages."""


def source_tree(project: Project, name: str) -> SourceTree | None:
    """Return the state of the source tree `name` is linked to, if any: its files, untracked ones too, but those git
    ignores, as a commit, the same for the same files and HEAD, which git archive makes the same archive of. On a
    builder, the commit pushed to it, see push().
    """
    if not (path := links(project).get(name)):
        return None
    if _git(path, "rev-parse", "--is-bare-repository") == "true":
        commit = _git(path, "rev-parse", "--verify", f"{PUSHED}^{{commit}}")
        return SourceTree(path, commit, commit[:12])
    head = _git(path, "rev-parse", "--verify", "HEAD^{commit}")
    with tempfile.TemporaryDirectory(prefix="xcraft-link-") as tmp:
        index = Path(tmp) / "index"
        if (current := path / _git(path, "rev-parse", "--git-path", "index")).exists():
            shutil.copy2(current, index)  # with its stat data: git hashes only the files changed since
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}
        _git(path, "add", "--all", env=env)
        files = _git(path, "write-tree", env=env)
    if files == _git(path, "rev-parse", "HEAD^{tree}"):
        commit = head
    else:  # of the date of HEAD, by xcraft: the same commit for the same files
        date = _git(path, "log", "-1", "--format=%cI", "HEAD")
        identity = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER") for what, value in
                    (("NAME", "xcraft link"), ("EMAIL", "xcraft@localhost"), ("DATE", date))}  # fmt: skip
        commit = _git(path, "commit-tree", files, "-p", head, "-m", "xcraft link", env={**os.environ, **identity})
    try:
        describe = _git(path, "describe", "--tags", "--always", "--dirty", "--abbrev=12")
    except LinkError:
        describe = head[:12]
    return SourceTree(path, commit, describe)


def push(source_tree: SourceTree, repository: str, ssh: str) -> None:
    """Push the commit of `source_tree` to the bare `repository` of a builder, through the command `ssh`: its history
    once, then what changed, whatever the repository of the tree is, like a worktree, without its hooks.
    """
    options = ["--quiet", "--force", "--no-verify", "--no-signed", "--no-follow-tags", "--recurse-submodules=no"]
    env = {**os.environ, "GIT_SSH_COMMAND": ssh, "GIT_SSH_VARIANT": "ssh"}
    _git(source_tree.path, "push", *options, repository, f"{source_tree.commit}:{PUSHED}", env=env)


def pushed_again(project: Project, name: str, stop: Event) -> SourceTree:
    """Return the state of the source tree `name` is linked to, as it is now: on a builder, once the machine of the tree
    pushed it there, see REQUEST, unless `stop` is set meanwhile. Raise a LinkError when it cannot be.
    """
    if not (found := source_tree(project, name)):
        msg = f"{name} is not linked to a source tree anymore"
        raise LinkError(msg)
    if _git(found.path, "rev-parse", "--is-bare-repository") != "true":
        return found
    request, taken, error = (found.path / f"{REQUEST}{suffix}" for suffix in ("", ".taken", ".error"))
    for left in (taken, error):  # by a shell interrupted
        left.unlink(missing_ok=True)
    request.touch()
    deadline = time.monotonic() + _PUSH_TIMEOUT
    while request.exists() or taken.exists():  # in this order: one becomes the other
        if stop.wait(0.1) or time.monotonic() > deadline:
            request.unlink(missing_ok=True)
            msg = f"the source tree of {name} was not copied to the builder as it is now"
            raise LinkError(msg)
    if error.exists():
        raise LinkError(error.read_text().strip())
    return source_tree(project, name) or found


def directory_hash(plain: str, source_tree: SourceTree | None) -> str:
    """Return the hash of the directory of a package, `plain`, with its source tree, if any: what its build trees get,
    see rpmbuild.prepare_tree().
    """
    if not source_tree:
        return plain
    sync = hashlib.sha256((BUILDENV / SYNC).read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps([plain, source_tree.commit, FORMAT, sync]).encode()).hexdigest()


def _setup(line: str) -> list[str]:
    """Return the lines replacing the %setup or %autosetup `line` of a package linked to its source tree, unless it
    does not unpack the main archive, with -T: keeping its directory, synchronized with the archive before rpmbuild, by
    SYNC, which the line naming them, before, tells, and unpacking the other archives it unpacks, with -a and -b.
    """
    directory, others, tokens = "%{name}-%{version}", [], line.split()[1:]
    while tokens:
        letters = token[1:] if (token := tokens.pop(0)).startswith("-") else ""
        for i, letter in enumerate(letters):
            if letter == "T":
                return []
            if letter in "abnpS":  # the options with a value, like -n src, -qn src, or -p1
                value = letters[i + 1 :] or (tokens.pop(0) if tokens else "")
                if letter == "n":
                    directory = value
                elif letter in "ab":
                    others += [f"-{letter}", value]
                break
    return [
        f": xcraft sync %{{SOURCE0}} %{{_builddir}}/{directory}",
        " ".join(["%setup -q -T -D -n", directory, *others]),
    ]


def spec_text(text: str) -> str:
    """Return the spec `text` of a package linked to its source tree: its main archive the tree's, ARCHIVE, without
    its patches, and the %setup or %autosetup of %prep unpacking it keeping the directory of the sources, synchronized
    with the archive, see _setup(): all of them, like its Source0, for those of the branches of an %if. The directory
    is the one of the %setup, of the builds of the package, which compile in it: those of the tree compile in the
    same, for the cache of the compilers, which tells the directories apart.
    """
    lines: list[str] = []
    prep, replaced, source = False, False, False
    for line in text.splitlines():
        if line.startswith("%prep"):
            prep = True
        elif _SECTION.match(line):
            prep = False
        if re.match(r"\s*Patch\d*\s*:", line, re.IGNORECASE) or (prep and re.match(r"%(auto)?patch\d*\b", line)):
            continue
        if re.match(r"\s*Source0?\s*:", line, re.IGNORECASE):  # rpm takes them indented too
            lines.append(f"Source0: {ARCHIVE}")
            source = True
        elif prep and re.match(r"%(auto)?setup\b", line) and (setup := _setup(line)):
            lines += setup
            replaced = True
        else:
            lines.append(line)
    if not replaced:
        msg = "its %prep has no %setup nor %autosetup, so it can't be made to use the source tree"
        raise LinkError(msg)
    if not source:
        lines.insert(0, f"Source0: {ARCHIVE}")
    return "\n".join(lines) + "\n"


def archive(source_tree: SourceTree, sources: Path) -> None:
    """Write the archive of `source_tree`, ARCHIVE, in `sources`, of a build tree."""
    _git(source_tree.path, "archive", "--format=tar", "-o", str(sources / ARCHIVE), source_tree.commit)


def stage(source_tree: SourceTree, spec: Path, sources: Path) -> None:
    """Stage `source_tree` in a build tree: its `spec` rewritten, see spec_text(), and its archive in `sources`, see
    archive().
    """
    spec.write_text(spec_text(spec.read_text()))
    archive(source_tree, sources)
