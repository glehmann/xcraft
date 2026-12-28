"""xcraft resolve and xcraft merge-spec: the conflicts of the release and the changelog of the specs."""

from __future__ import annotations

import contextlib
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from xcraft import branches, process
from xcraft.buildenv.buildlock import builds_path
from xcraft.buildenv.lock import CONFLICT, conflict_sides, lock_path, resolve_conflicts
from xcraft.commands import Buffers, package_argument, read_buffers, unprepared_project, write_buffers
from xcraft.display import console, hint
from xcraft.packaging import release
from xcraft.packaging.specs import main_spec
from xcraft.project import Project, ProjectNotFoundError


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
    """Return the base, ours and theirs of `text`, with conflicts marked, see conflict_sides(), or None. A conflict
    without its base takes `base`, the base of the whole file, raising without it.
    """
    marked, sides = conflict_sides(text)
    if len(sides) == 1:
        return None
    if (base := base if marked is None else marked) is None:
        msg = (
            "This conflict has no common ancestor in its markers, so xcraft can't resolve it. For future Git "
            "conflicts, set merge.conflictStyle = diff3"
        )
        raise typer.BadParameter(msg)
    if len(sides) > 2:  # noqa: PLR2004, ours and theirs
        msg = f"This conflict has {len(sides)} sides. Merge two sides at a time."
        raise typer.BadParameter(msg)
    return base, sides[0], sides[1]


def resolve(
    packages: Annotated[
        list[str] | None, package_argument("Limit the merge to these specs. Omit to process all specs and xcraft.lock.")
    ] = None,
    buffers: Buffers = False,
) -> None:
    """Resolve merge conflicts in RPM specs and xcraft.lock.

    After a merge, rebase or cherry-pick, xcraft merges Release and %changelog changes and preserves manual
    resolutions. Other conflicts stay marked. xcraft exits with status 1 if spec conflicts remain.

    Conflict markers must include the common ancestor, as in Git's diff3 format, unless Git's merge index provides
    it. See xcraft merge-spec for release numbering.

    With no package names and without --buffers, xcraft also resolves xcraft.lock. It keeps the newer upstream
    version and drops conflicting entries for the next command to resolve. Run xcraft build --ids to resolve
    xcraft.builds.
    """
    texts = read_buffers() if buffers else {}
    with contextlib.redirect_stdout(sys.stderr) if buffers else contextlib.nullcontext():
        project = unprepared_project(packages)
        diff = branches.git(project, "diff", "--name-only", "--relative", "--diff-filter=U")
        unmerged = diff.splitlines() if diff else []
        files, left = _resolved_files(project, packages, texts, unmerged, write=not buffers)
        if not buffers and not packages:
            _resolve_locks(project, unmerged, left=left)
    if buffers:
        write_buffers(files)
    if left:
        raise typer.Exit(1)


def _merge_base(project: Project, path: str) -> str:
    """Return the base of the spec `path` in the git merge in progress, empty without a common ancestor."""
    # not stripped, as branches.git() does
    shown = process.run(["git", "-C", str(project.root), "show", f":1:{path}"], check=False, capture=True)
    return shown.stdout if shown.returncode == 0 else ""


def _resolved_files(
    project: Project, packages: list[str] | None, texts: dict[Path, str], unmerged: list[str], *, write: bool
) -> tuple[dict[Path, str], bool]:
    """Return the specs of `packages`, or all, with their conflicts resolved, by file, and whether some are left, from
    `texts` or the disk, showing them; with `write`, write them, and add those `unmerged` resolved to the index of a git
    merge.
    """
    dirs = project.package_dirs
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
            left.append(f"{name}: unresolved conflicts in {path}")
            continue
        resolved.append(name)
        if write and path in unmerged:
            branches.git(project, "add", "--", path)
    for line in [*(f"{n}: resolved" for n in resolved), *left]:
        console.print(line, markup=False)
    if not resolved and not left:
        console.print("No conflicts found in the selected specs.")
    if left:
        hint("Resolve the remaining spec conflicts, then update build IDs with ", "xcraft build --ids")
    return files, bool(left)


def _resolve_locks(project: Project, unmerged: list[str], *, left: bool) -> None:
    """Write xcraft.lock without its merge conflicts, adding it to the index of a git merge, and hint at resolving those
    of xcraft.builds, but when conflicts are `left` in the specs: their hint says so.
    """
    if resolve_conflicts(project) and (path := lock_path(project).name) in unmerged:
        branches.git(project, "add", "--", path)
    if not left and CONFLICT.search(project.read(builds_path(project)) or ""):
        hint("use ", "xcraft build --ids", " to resolve the conflicts in xcraft.builds")


def merge_spec(
    base: Annotated[Path, typer.Argument(help="Common ancestor spec.")],
    ours: Annotated[
        Path, typer.Argument(help="Our side (git's %A). xcraft overwrites this file unless you set --output.")
    ],
    theirs: Annotated[Path, typer.Argument(help="Their side (git's %B).")],
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Write the merged spec to this path instead of OURS.", show_default=False),
    ] = None,
    path: Annotated[
        str | None,
        typer.Option(
            help="Use only this repository path to identify the official side. Pass Git's %P or jj's $path.",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Merge two RPM specs and resolve release and changelog conflicts.

    Use as a Git merge driver or a jj merge tool. xcraft configures the Git driver for merge=xcraft in
    .gitattributes.

    If both sides bumped the release, xcraft numbers the branch change after the official release. It puts the
    branch entry first with today's date. The branch entry is the one absent from all official branches.

    xcraft writes the result to OURS unless you set --output. If conflicts remain, xcraft writes the markers and
    exits with status 1.
    """
    try:
        project: Project | None = Project.find()
    except ProjectNotFoundError:
        project = None
    text, conflicted = _merged(project, *(p.read_text() for p in (base, ours, theirs)), path and f":(top){path}")
    (output or ours).write_text(text)
    if conflicted:
        raise typer.Exit(1)
