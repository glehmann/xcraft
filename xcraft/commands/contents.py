"""xcraft contents."""

from __future__ import annotations

import re
import sys
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape
from rich.table import Table

from xcraft import branches
from xcraft.buildenv import resolution
from xcraft.commands import Arch, Maintenance, prepared_project
from xcraft.display import console, print_wide
from xcraft.distribution import contents

if TYPE_CHECKING:
    from xcraft.distribution.contents import Change, Contents
    from xcraft.project import Project

_BINARY_SETS = ("base", "build", "iso", "install.img")


def _table(current: Contents) -> Table:
    """Return the table of the packages of all the sets, by source package, ours first, with the sets of each."""
    kinds = [k for k in _BINARY_SETS if k in current.sets]
    binaries: dict[str, dict[str, contents.Entry]] = {}
    for kind in kinds:
        for name, entry in current.sets[kind].items():
            binaries.setdefault(entry.source, {})[name] = entry
    sources = {n: e for k in ("base/Source", "build/Source") for n, e in current.sets.get(k, {}).items()}
    table = Table("package", "version", *kinds, box=None, pad_edge=False, header_style="bold")
    for source in sorted(binaries, key=lambda s: (not next(iter(binaries[s].values())).ours, s)):
        marks = ["✓" if source in current.sets.get(f"{k}/Source", {}) else "" for k in kinds]
        table.add_row(f"[bold]{source}[/] (source)", sources[source].evr if source in sources else "", *marks)
        for name, entry in sorted(binaries[source].items()):
            table.add_row(f"  {name}", entry.evr, *("✓" if name in current.sets[k] else "" for k in kinds))
    return table


def _show(current: Contents) -> None:
    print_wide(_table(current))
    for kind, packages in current.sets.items():
        ours = sum(e.ours for e in packages.values())
        console.print(f"{kind}: {len(packages)} packages, {ours} ours, {len(packages) - ours} upstream")


def _show_why(current: Contents, name: str) -> None:
    if not (paths := contents.why(current, name)):
        msg = f"{name} is in no set of binary packages of the snapshot"
        raise typer.BadParameter(msg)
    by_path: dict[tuple[str, ...], list[str]] = {}
    for kind, steps in paths.items():
        by_path.setdefault(tuple(steps), []).append(kind)
    for steps, kinds in by_path.items():
        path = ", ".join([name, *steps]) if steps else f"{name}, with no recorded dependency path"
        console.print(escape(f"{', '.join(kinds)}: {path}"))


def _change(new: Contents, kind: str, change: Change, *, markdown: bool) -> str:
    """Return the line of a `change` of the set `kind`, of the `new` contents."""
    name = f"`{change.name}`" if markdown else change.name
    source = f" (source {change.entry.source})" if change.entry.source != change.name else ""
    if change.old is None:
        why = f", {why}" if (why := contents.reason(new, kind, change.name)) else ""
        return f"{'- added' if markdown else '  +'} {name} {change.entry.evr}{source}{why}"
    if change.new is None:
        return f"{'- removed' if markdown else '  -'} {name} {change.old.evr}{source}"
    old, new_ = change.old.evr, change.new.evr
    if change.old.arch != change.new.arch:
        old, new_ = f"{old}.{change.old.arch}", f"{new_}.{change.new.arch}"
    return f"{'- updated' if markdown else '  ~'} {name} {old} → {new_}{source}"


_COUNTS = {
    "added": lambda c: c.old is None,
    "updated": lambda c: c.old is not None and c.new is not None,
    "removed": lambda c: c.new is None,
}


def _show_diff(old: Contents, new: Contents, only: str | None, *, markdown: bool) -> None:
    """Show what changed from `old` to `new`, by set: of the binary sets, or `only` one, as Markdown with `markdown`."""
    lines = []
    for kind, changed in contents.changes(old, new).items():
        if (only or kind) != kind or (not only and kind.endswith("/Source")):
            continue
        counts = {what: sum(test(c) for c in changed) for what, test in _COUNTS.items()}
        title = f"{kind}: " + ", ".join(f"{n} {what}" for what, n in counts.items() if n)
        lines += ["", f"**{title}**" if markdown else title]
        lines += [_change(new, kind, c, markdown=markdown) for c in changed]
    text = "\n".join(lines[1:]) if lines else "no change of the packages"
    if markdown:
        sys.stdout.write(text + "\n")
    else:
        console.print(escape(text))


def _published(project: Project, stage: str) -> Contents:
    """Return the contents of the published snapshot `stage`, as <remote>@<stage>[/<snapshot>]."""
    if not (match := re.fullmatch(r"([^@/]+)@([^@/]+)(?:/([^@/]+))?", stage)):
        msg = "a published snapshot, as <remote>@<stage>[/<snapshot>], like main@incoming or main@incoming/latest"
        raise typer.BadParameter(msg, param_hint="--diff-stage")
    name, stage, name_of_snapshot = match[1], str(match[2]), str(match[3] or "latest")
    if not (storage := next((s for n, s in project.config.remote.items() if n == name), None)):
        msg = f"no {name} remote storage: see [remote.{name}] in xcraft.toml"
        raise typer.BadParameter(msg, param_hint="--diff-stage")
    with project.tmp_dir("contents") as work:
        return contents.published(project, storage, stage, name_of_snapshot, work)


def contents_(
    only: Annotated[
        str | None,
        typer.Option(
            "--set",
            help=f"Show only this set, as a list of NEVRAs: {', '.join(contents.SETS)}.",
            show_default=False,
        ),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Show all the sets, as JSON.")] = False,
    why: Annotated[
        str | None,
        typer.Option(help="Show why this binary package is in each set it is in.", show_default=False),
    ] = None,
    diff: Annotated[
        str | None,
        typer.Option(
            help="Show what changed since this revision of git, like master, or of jj, like a change id.",
            show_default=False,
        ),
    ] = None,
    diff_stage: Annotated[
        str | None,
        typer.Option(
            help="Show what changed since a published snapshot, <remote>@<stage>\\[/<snapshot>], like main@incoming.",
            show_default=False,
        ),
    ] = None,
    markdown: Annotated[bool, typer.Option(help="Show the changes as Markdown, for a comment.")] = False,
    arch: Arch = None,
    _maintenance: Maintenance = None,
) -> None:
    """Show what a snapshot of the checkout would contain, without building: the packages of each repository and of the
    ISO, with their versions.

    By set: the repositories base and build, with their source packages, and the repository of the ISO and install.img.

    Our packages have their final versions, as once on the main branch. The debuginfo and debugsource packages are not
    shown.
    """
    if only and only not in contents.SETS:
        msg = f"unknown set: {only}, not one of {', '.join(contents.SETS)}"
        raise typer.BadParameter(msg, param_hint="--set")
    if diff and diff_stage:
        msg = "--diff and --diff-stage compare with one snapshot only"
        raise typer.BadParameter(msg)
    project = prepared_project(arch=arch)
    current = contents.contents(project)
    if diff or diff_stage:
        if diff:
            if not (commit := branches.revision_commit(project, diff)):
                msg = f"{diff} is no revision of git, nor one revision of jj"
                raise typer.BadParameter(msg, param_hint="--diff")
            with contents.worktree(project, commit) as other:
                resolution.prepare(other)
                old = contents.contents(other)
        else:
            old = _published(project, diff_stage or "")
        _show_diff(old, current, only, markdown=markdown)
    elif why:
        _show_why(current, why)
    elif as_json:
        sys.stdout.write(current.model_dump_json(indent=1) + "\n")
    elif only:
        for name, entry in current.sets.get(only, {}).items():
            sys.stdout.write(f"{name}-{entry.evr}.{entry.arch}\n")
    else:
        _show(current)
