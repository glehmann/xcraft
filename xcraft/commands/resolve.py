"""xcraft resolve and xcraft merge-spec: the conflicts of the release and the changelog of the specs."""

from __future__ import annotations

import contextlib
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from xcraft import branches, process
from xcraft.buildenv.buildlock import builds_path
from xcraft.buildenv.lock import lock_path, resolve_conflicts
from xcraft.commands import Buffers, package_argument, read_buffers, write_buffers
from xcraft.display import console, hint
from xcraft.packaging import release
from xcraft.packaging.specs import main_spec
from xcraft.project import Project, ProjectNotFoundError

_CONFLICT_RE = re.compile(r"^<{7}", re.MULTILINE)
_MARKER_RE = re.compile(r"(<{7,}|\|{7,}|={7,}|>{7,})(?: .*)?\n?")
_NEXT: dict[tuple[str | None, str], str | None] = {
    (None, "<"): "ours",
    ("ours", "|"): "base",
    ("base", "="): "theirs",
    ("theirs", ">"): None,
}
"""The side of a conflict after a marker, by side before it and marker."""


def _official(project: Project | None, spec: str, path: str | None, *, preview: bool = False) -> bool:
    """Return whether the latest changelog entry of `spec` is of an official branch, or of a preview with `preview`, see
    branches.in_official().
    """
    return bool(project and branches.in_official(project, release.latest_entry(spec), path, preview=preview))


def _preview(project: Project | None) -> bool:
    """Return whether the checkout is on a preview, or forks from one, see branches.preview(); False when unknown."""
    try:
        return bool(project and branches.preview(project))
    except branches.BranchError:
        return False


def _merged(project: Project | None, base: str, ours: str, theirs: str, path: str | None) -> tuple[str, bool]:
    """Return the merge of the specs `ours` and `theirs` from `base`, and whether it has conflicts left. Theirs is the
    official side when its latest entry is official and ours' is not, like when master is merged into a branch; ours
    otherwise. On a preview, its side is the official one when neither side's is of the other official branches, and
    the branch takes a release under the official one when the latest entry of the official side is master's.
    """
    official = _official(project, theirs, path) and not _official(project, ours, path)
    if (preview := _preview(project)) and not official and not _official(project, ours, path):
        official = _official(project, theirs, path, preview=True) and not _official(project, ours, path, preview=True)
    sub = preview and _official(project, theirs if official else ours, path)
    return release.merged_spec(base, ours, theirs, theirs_official=official, day=datetime.now(UTC).date(), sub=sub)


def _sides(text: str, base: str | None = None) -> tuple[str, str, str] | None:
    """Return the base, ours and theirs of `text`, with conflicts marked as git's diff3, or jj's git style, or None. The
    lines out of the conflicts are on all sides. A conflict without its base takes `base`, the base of the whole file,
    raising without it.
    """
    sides: dict[str, list[str]] = {"base": [], "ours": [], "theirs": []}
    state: str | None = None
    found = baseless = False
    size = 0
    for line in text.splitlines(keepends=True):
        # in a conflict, only the markers of its size: git nests the conflicts of the merge bases, with longer ones
        marker = m[1] if (m := _MARKER_RE.fullmatch(line)) and (state is None or len(m[1]) == size) else ""
        if (state, marker[:1]) in _NEXT:
            state, found, size = _NEXT[state, marker[:1]], True, len(marker)
        elif (state, marker[:1]) == ("ours", "="):
            state, baseless = "theirs", True
        else:
            for side in sides if state is None else (state,):
                sides[side].append(line)
    if baseless and base is None:
        msg = (
            "a conflict has no base, so it can't be resolved: set merge.conflictStyle = diff3 for git, or "
            "ui.conflict-marker-style = "
        )
        raise typer.BadParameter(msg + '"git" for jj')
    marked, ours, theirs = ("".join(lines) for lines in sides.values())
    return (base if baseless and base is not None else marked, ours, theirs) if found else None


def resolve(
    packages: Annotated[list[str] | None, package_argument("Packages whose specs to resolve, all by default.")] = None,
    buffers: Buffers = False,
) -> None:
    """Resolve the conflicts of the release and the changelog of the specs, and of xcraft.lock, left by a merge, a
    rebase or a cherry-pick.

    The sides of the conflicts marked in the specs are merged, with the conflicts resolved by hand kept. They must have
    their base, git's diff3 style, or jj's "git" one, but in a merge of git in progress, whose index has it. The spec of
    a branch bumped as its official line, like master, takes the release after it, and its changelog entry the first
    place, of today, see xcraft merge-spec. The other conflicts are left marked in the specs. Exits with 1 then.

    Without packages, xcraft.lock is written without its conflicts too: with the newer version of the upstream packages
    the sides locked differently, and without the entries in conflict, which the next command resolves again. The
    conflicts of xcraft.builds are left to xcraft build --ids, which gives their build IDs again.
    """
    texts = read_buffers() if buffers else {}
    with contextlib.redirect_stdout(sys.stderr) if buffers else contextlib.nullcontext():
        files, left = _resolved_files(packages, texts, write=not buffers)
        if not buffers and not packages:
            _resolve_locks(left=left)
    if buffers:
        write_buffers(files)
    if left:
        raise typer.Exit(1)


def _merge_base(project: Project, path: str) -> str:
    """Return the base of the spec `path` in the git merge in progress, empty without a common ancestor."""
    # not stripped, as branches.git() does
    shown = process.run(["git", "-C", str(project.root), "show", f":1:{path}"], check=False, capture=True)
    return shown.stdout if shown.returncode == 0 else ""


def _resolved_files(packages: list[str] | None, texts: dict[Path, str], *, write: bool) -> tuple[dict[Path, str], bool]:
    """Return the specs of `packages`, or all, with their conflicts resolved, by file, and whether some are left, from
    `texts` or the disk, showing them; with `write`, write them, and add those resolved to the index of a git merge.
    """
    project = Project.find()
    dirs = project.package_dirs
    if unknown := sorted(set(packages or []) - dirs.keys()):
        msg = f"unknown packages: {', '.join(unknown)}"
        raise typer.BadParameter(msg)
    unmerged = set((branches.git(project, "diff", "--name-only", "--relative", "--diff-filter=U") or "").splitlines())
    files: dict[Path, str] = {}
    left, resolved = [], []
    for name in packages or sorted(dirs):
        file = main_spec(dirs[name]).resolve()  # the file of a link
        path = file.relative_to(project.root.resolve()).as_posix()
        base = _merge_base(project, path) if path in unmerged else None
        if not (sides := _sides(texts[file] if file in texts else file.read_text(), base)):
            continue
        files[file], conflicted = _merged(project, *sides, path)
        if write:
            file.write_text(files[file])
        if conflicted:
            left.append(f"{name}: conflicts left in {path}")
            continue
        resolved.append(name)
        if write and path in unmerged:
            branches.git(project, "add", "--", path)
            unmerged.discard(path)
    for line in [*(f"{n}: resolved" for n in resolved), *left]:
        console.print(line, markup=False)
    if not resolved and not left:
        console.print("no conflict in the specs")
    if left:
        hint("resolve the conflicts left in the specs, then build with ", "xcraft build --ids")
    return files, bool(left)


def _resolve_locks(*, left: bool) -> None:
    """Write xcraft.lock without its merge conflicts, adding it to the index of a git merge, and hint at resolving those
    of xcraft.builds, but when conflicts are `left` in the specs: their hint says so.
    """
    project = Project.find()
    unmerged = (branches.git(project, "diff", "--name-only", "--relative", "--diff-filter=U") or "").splitlines()
    if resolve_conflicts(project) and (path := lock_path(project).name) in unmerged:
        branches.git(project, "add", "--", path)
    if not left and _CONFLICT_RE.search(project.read(builds_path(project)) or ""):
        hint("use ", "xcraft build --ids", " to resolve the conflicts in xcraft.builds")


def merge_spec(
    base: Annotated[Path, typer.Argument(help="The spec of the common ancestor.")],
    ours: Annotated[Path, typer.Argument(help="Our spec, written with the merge without --output.")],
    theirs: Annotated[Path, typer.Argument(help="Their spec.")],
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="The file of the merge, rather than OURS.", show_default=False)
    ] = None,
    path: Annotated[
        str | None,
        typer.Option(
            help="The path of the spec in the repository, git's %P, jj's $path: its official side is told by that "
            "spec only, rather than by all of them.",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Merge the specs OURS and THEIRS from BASE, resolving the conflicts of their release and their changelog.

    The merge driver of git, which xcraft configures for the files of merge=xcraft in .gitattributes, or a merge tool
    of jj. When both bumped the release, the spec of the branch takes the release after the one of its official line,
    like master, and its changelog entry the first place, of today: the side whose latest entry is in no official
    branch. Exits with 1 when conflicts are left, marked.
    """
    try:
        project: Project | None = Project.find()
    except ProjectNotFoundError:
        project = None
    text, conflicted = _merged(project, *(p.read_text() for p in (base, ours, theirs)), path and f":(top){path}")
    (output or ours).write_text(text)
    if conflicted:
        raise typer.Exit(1)
