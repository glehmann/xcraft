"""Patchsets: the commits of a git branch, exported as patches of a package.

The patches are listed in the spec in a block managed by xcraft, recording
where they come from, and applied by ``%autosetup`` or ``%autopatch``, in
the order of their numbers.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from xcraft import branches
from xcraft.packaging import specs
from xcraft.packaging.sources import archive_name
from xcraft.process import git, run_bytes

if TYPE_CHECKING:
    from collections.abc import Callable

    from xcraft.packages import Package
    from xcraft.project import Project

BEGIN = "# xcraft patchset: "
END = "# end of xcraft patchset"
_PATCH_RE = re.compile(r"^Patch(\d+)\s*:\s*(\S+)\s*$", re.MULTILINE)
_USED_RE = re.compile(r"^(?:Patch|Source)\d*\s*:\s*(\S+)\s*$", re.MULTILINE)
"""The files a spec uses, as its patches and sources."""
_ENTRY_RE = re.compile(r"^%changelog[ \t]*\n(\*.*\n?)((?:(?!\*).*\n?)*)", re.MULTILINE)
"""The latest changelog entry: its first line, and its items."""
_LISTS = {"added": "- Add new patches:", "removed": "- Removed patches:", "updated": "- Updated patches:"}
"""The lists of the patches of the changelog entries, by change."""


class PatchsetError(RuntimeError):
    """Raised when a patchset cannot be exported."""


def _origin(repo: Path) -> str:
    """Return the URL of the origin remote of a git repository, or its path without one."""
    try:
        return git("-C", str(repo), "remote", "get-url", "origin")
    except subprocess.CalledProcessError:
        return str(repo.resolve())


def repo_name(repo: Path) -> str:
    """Return the name of a git repository: the one of its origin remote, or of its directory."""
    return _origin(repo).rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")


def guess_package(name: str, packages: dict[str, Package]) -> str | None:
    """Return the package of the project `name`: same directory or spec name, or a Source0 named after it."""
    for package, metadata in sorted(packages.items()):
        if name in (package, metadata.binaries[0].name if metadata.binaries else None) or re.fullmatch(
            rf"{re.escape(name)}-\d.*", archive_name(metadata.source0)
        ):
            return package
    return None


def guess_base(repo: Path, version: str) -> str:
    """Return the tag of `version` in the repository, which must be an ancestor of HEAD."""
    for tag in (f"v{version}", version):
        try:
            git("-C", str(repo), "merge-base", "--is-ancestor", tag, "HEAD")
        except subprocess.CalledProcessError:
            continue
        return tag
    msg = f"no tag v{version} or {version} under HEAD, give the base of the patchset with --base"
    raise PatchsetError(msg)


def export(repo: Path, base: str, dest: Path) -> list[Path]:
    """Export the commits of `base`..HEAD in `repo` as patches in `dest`, in order."""
    # the patches stay the same when the commits are only rebased, --zero-commit, and whoever exports them: the options
    # given rather than those of the user's configuration
    output = git(
        "-C", str(repo), "format-patch", "--no-numbered", "--no-signature", "--zero-commit", "--no-stat",
        "--abbrev=12", "--diff-algorithm=myers", "-o", str(dest), f"{base}..HEAD",
    )  # fmt: skip
    return [Path(line) for line in output.splitlines()]


def _subject(patch: str) -> str:
    m = re.search(r"^Subject: (?:\[PATCH[^]]*\] )?(.*(?:\n .*)*)", patch, re.MULTILINE)
    return " ".join(str(m[1]).split()) if m else ""


def _identity(patch: str) -> tuple[str, str, str]:
    """Return the subject, the author and the date of the commit `patch` is an export of: what a rebase keeps."""
    author, date = (re.search(rf"^{field}: (.*)$", patch, re.MULTILINE) for field in ("From", "Date"))
    return _subject(patch), str(author[1]).strip() if author else "", str(date[1]).strip() if date else ""


@dataclass
class Update:
    """The changes of a patchset update."""

    added: list[str]
    removed: list[str]
    updated: list[str]
    """Patches of the same names whose changes differ."""
    replaced: list[str]
    """Patches of the spec outside of a patchset block, replaced as previous exports of the same commits."""


def _change(patch: str) -> str:
    """Return the change of `patch`: its diff, without what depends on the export, its index lines, whose hashes take
    the length of the user's configuration, and the signature of git's version.
    """
    diff = re.sub(r"\n-- \n[^\n]*\n*\Z", "\n", patch[patch.find("\ndiff --git ") :] if "\ndiff --git " in patch else "")
    return "".join(line for line in diff.splitlines(keepends=True) if not line.startswith("index "))


def _logged(spec: str, changes: dict[str, list[str]]) -> str:
    """Return `spec` with the patches `changes`, by kind of _LISTS, listed in its latest changelog entry, in place of
    those it lists, as in sm.spec.
    """
    if not (m := _ENTRY_RE.search(spec)):
        return spec
    body = str(m[2])
    items = body.rstrip("\n")
    kept, listing = [], False
    for line in items.split("\n") if items else []:
        listing = line in _LISTS.values() or (listing and re.fullmatch(r"  - \S+", line) is not None)
        if not listing:
            kept.append(line)
    for kind, header in _LISTS.items():
        kept += [header, *(f"  - {patch}" for patch in changes[kind])] if changes[kind] else []
    # the blank lines after the items, before the next entry
    return (
        spec[: m.start(2)] + "".join(f"{line}\n" for line in kept) + body[len(items) + bool(items) :] + spec[m.end(2) :]
    )


def _patches(spec: str, read: Callable[[str], str | None]) -> dict[str, tuple[str, str]]:
    """Return the changes of the patches of `spec`, see _change(), and their subjects, by name, from their contents
    `read` gives.
    """
    return {
        name: (_change(text), _subject(text))
        for m in _PATCH_RE.finditer(spec)
        if (text := read(name := Path(m.group(2)).name)) is not None
    }


def _forked(project: Project, spec: Path) -> tuple[str | None, dict[str, tuple[str, str]]] | None:
    """Return the first line of the latest changelog entry of `spec` on the branch the checkout forks from, if any,
    and the changes and subjects of its patches there, see _patches(), or None without that branch.
    """
    if not (fork := branches.fork_point(project)):
        return None
    directory = spec.parent.relative_to(project.root).as_posix()

    def read(name: str) -> str | None:
        try:
            return run_bytes(["git", "-C", str(project.root), "show", f"{fork.commit}:./{directory}/{name}"]).decode(
                errors="surrogateescape"
            )
        except subprocess.CalledProcessError:
            return None

    text = (read(spec.name) or "").replace("\r\n", "\n")  # parsed as read_text() reads the spec of the checkout
    return (str(m[1]) if (m := _ENTRY_RE.search(text)) else None), _patches(text, read)


def _place(
    spec: Path, pkg_dir: Path, commits: set[tuple[str, str, str]], *, adopt: bool
) -> tuple[list[str], int, int, list[str], list[str]]:
    """Return the lines of `spec`, where its patchset block goes, from its start to its end, the patches it replaces,
    and those of them outside of a block, previous exports of the `commits`, see _identity(), or, to `adopt`, of their
    subjects. Raise on those of their subjects only otherwise: they may be other patches.
    """
    lines = spec.read_text().splitlines(keepends=True)
    if (start := next((i for i, line in enumerate(lines) if line.startswith(BEGIN)), None)) is not None:
        if (end := next((i + 1 for i in range(start, len(lines)) if lines[i].startswith(END)), None)) is None:
            msg = f"{spec.name} has no {END.removeprefix('# ')!r} after its {BEGIN.strip()!r}"
            raise PatchsetError(msg)
        return lines, start, end, [m.group(2) for line in lines[start:end] if (m := _PATCH_RE.match(line))], []
    subjects = {subject for subject, _, _ in commits}
    found = {
        i: (m.group(2), identity) for i, line in enumerate(lines)
        if (m := _PATCH_RE.match(line)) and (pkg_dir / m.group(2)).is_file()
        and (identity := _identity((pkg_dir / m.group(2)).read_bytes().decode(errors="surrogateescape")))[0] in subjects
    }  # fmt: skip
    if not adopt and (unsure := sorted(name for name, identity in found.values() if identity not in commits)):
        msg = (
            f"patches of the same subjects as commits, but not of their authors and dates: {', '.join(unsure)}; "
            "--adopt replaces them, as exports of these commits"
        )
        raise PatchsetError(msg)
    matching = {i: name for i, (name, _) in found.items()}
    if matching:
        start = min(matching)
        lines = [line for i, line in enumerate(lines) if i == start or i not in matching]
        return lines, start, start + 1, list(matching.values()), list(matching.values())
    # after the last patch, or the last source, out of the %if of those of some targets only
    start, depth, pending = 0, 0, False
    for i, line in enumerate(lines):
        if re.match(r"\s*%if", line):
            depth += 1
        elif re.match(r"\s*%endif\b", line):
            depth -= 1
            if pending and not depth:
                start, pending = i + 1, False
        elif re.match(r"\s*(Patch|Source)\d*\s*:", line, re.IGNORECASE):
            start, pending = (start, True) if depth else (i + 1, False)
    return lines, start, start, [], []


def check_applied(project: Project, pkg_dir: Path, patches: list[str]) -> None:
    """Check that the %prep of the spec in `pkg_dir`, a package directory of `project`, applies the `patches`, for each
    target the package builds on, as rpm expands it: raise PatchsetError otherwise.
    """
    for platform in project.all_platforms():
        package = specs.parse(platform, [pkg_dir])[pkg_dir.name]
        if package.error:
            msg = f"the spec of {pkg_dir.name} cannot be parsed for {platform.arch}: {package.error}"
            raise PatchsetError(msg)
        if not package.excluded and (missing := [p for p in patches if p not in package.applied]):
            msg = (
                f"the %prep of {pkg_dir.name} does not apply {', '.join(missing)} for {platform.arch}: a patchset needs"
                " %autosetup, or %autopatch applying it"
            )
            raise PatchsetError(msg)


def update_patchset(
    pkg_dir: Path,
    spec: Path,
    repo: Path,
    base: str,
    first: int,
    *,
    adopt: bool = False,
    project: Project | None = None,
) -> Update:
    """Replace the patchset of the package in `pkg_dir` with the commits of `base`..HEAD in `repo`, and the patches of
    the spec which are previous exports of them, see _place(), with `adopt`.

    With `project`, the package directory as it would be is checked first, see check_applied(), and left as it is
    when its spec would not apply the patches.
    """
    with tempfile.TemporaryDirectory(prefix="xcraft-patchset-") as tmp:
        patches = export(repo, base, Path(tmp))
        if not patches:
            msg = f"no commit in {base}..HEAD"
            raise PatchsetError(msg)
        lines, start, end, old, replaced = _place(
            spec, pkg_dir, {_identity(p.read_bytes().decode(errors="surrogateescape")) for p in patches}, adopt=adopt
        )
        others = {int(m.group(1)) for m in _PATCH_RE.finditer("".join(lines[:start] + lines[end:]))}
        numbers = range(first, first + len(patches))
        if clashes := sorted(others & set(numbers)):
            msg = f"patch numbers {first}-{numbers[-1]} are used by other patches ({clashes[0]}...), see --first"
            raise PatchsetError(msg)
        names = [p.name for p in patches]
        # those the spec uses besides the patchset, rather than files it does not use, like a patch dropped from it
        used = {Path(m.group(1)).name for m in _USED_RE.finditer("".join(lines[:start] + lines[end:]))}
        if clobbered := sorted(set(names) & used - set(old)):
            msg = f"the patches would overwrite files of the package outside of the patchset: {', '.join(clobbered)}"
            raise PatchsetError(msg)
        head = git("-C", str(repo), "rev-parse", "--short=12", "HEAD")
        branch = git("-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD")
        block = [
            f"{BEGIN}{_origin(repo)} {branch} {base}..{head}\n",
            *(f"Patch{number}: {patch.name}\n" for number, patch in zip(numbers, patches, strict=True)),
            f"{END}\n",
        ]
        text = "".join(lines[:start] + block + lines[end:])
        added, removed = sorted(set(names) - set(old)), sorted(set(old) - set(names))
        updated = sorted(
            p.name for p in patches
            if p.name in old and (pkg_dir / p.name).is_file()
            and _change((pkg_dir / p.name).read_bytes().decode(errors="surrogateescape"))
            != _change(p.read_bytes().decode(errors="surrogateescape"))
        )  # fmt: skip

        def write(dest: Path) -> None:
            (dest / spec.relative_to(pkg_dir)).write_text(text)
            for name in set(old) - set(names):
                (dest / name).unlink(missing_ok=True)
            for patch in patches:
                (dest / patch.name).write_bytes(patch.read_bytes())

        if project:
            with project.tmp_dir("patchset") as staged:
                shutil.copytree(pkg_dir, staged / pkg_dir.name)
                write(staged / pkg_dir.name)
                check_applied(project, staged / pkg_dir.name, names)
        write(pkg_dir)
    return Update(added=added, removed=removed, updated=updated, replaced=replaced)


def _changes(current: dict[str, tuple[str, str]], before: dict[str, tuple[str, str]]) -> dict[str, list[str]]:
    """Return the patches added, removed and updated, by kind of _LISTS, from those `before` to those `current`, by
    name, with their changes and subjects, see _patches(). A patch renamed, like by a commit inserted before it, which
    numbers it again, is paired with the one it was by its change, and then not listed, or else by its subject, and
    listed as updated: when one patch only of each side has it.
    """
    added, removed = sorted(current.keys() - before.keys()), sorted(before.keys() - current.keys())
    updated = [n for n in current.keys() & before.keys() if current[n][0] != before[n][0]]
    for field in (0, 1):
        news, olds = Counter(current[n][field] for n in added), Counter(before[n][field] for n in removed)
        paired = {n for n in added if current[n][field] and news[current[n][field]] == olds[current[n][field]] == 1}
        values = {current[n][field] for n in paired}
        added = [n for n in added if n not in paired]
        removed = [n for n in removed if before[n][field] not in values]
        updated += paired if field else []
    return {"added": added, "removed": removed, "updated": sorted(updated)}


def log_patches(project: Project, spec: Path) -> bool | None:
    """List the patches of `spec` added, removed and updated since the branch the checkout forks from in its latest
    changelog entry, in place of those it lists, see _logged(), and return True; False, listing nothing, when that
    entry is the one of that branch, released, and some patches changed; None without an entry, or that branch.
    """
    text = spec.read_text()
    if not (entry := _ENTRY_RE.search(text)) or not (forked := _forked(project, spec)):
        return None
    released, before = forked

    def read(name: str) -> str | None:
        return path.read_bytes().decode(errors="surrogateescape") if (path := spec.parent / name).is_file() else None

    changes = _changes(_patches(text, read), before)
    if entry[1] == released:
        return False if any(changes.values()) else None
    if (logged := _logged(text, changes)) != text:
        spec.write_text(logged)
    return True
