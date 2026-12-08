"""xcraft patchset."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.display import console, hint
from xcraft.packaging import release, specs
from xcraft.packaging.patchset import guess_base, guess_package, log_patches, repo_name, update_patchset
from xcraft.packaging.specs import main_spec
from xcraft.project import Project


def _log_patches(project: Project, package: str, spec: Path, repo: Path, *, bump: bool, message: str) -> None:
    """List the patches changed in the latest changelog entry of the `spec` of `package`, see log_patches(); when it
    is released, in a new one, with `bump`, with its summary `message`, or else hint at it, with the repository of
    the patchset `repo`.
    """
    if log_patches(project, spec) is not False:
        return
    if not bump:
        hint(
            "the patches are not listed in the changelog, whose latest entry is released: list them in a new one with ",
            f"xcraft patchset {escape(str(repo))} --package {package}",
            ", without --no-bump",
        )
        return
    before = project.parsed
    with project.exclusive():
        after = release.update_specs(
            project,
            before,
            [package],
            version="",
            author=release.author(project),
            message=message,
            day=datetime.now(UTC).date(),
        )
    console.print(f"[bold]{package}[/]: {release.evr(before[package])} -> {release.evr(after[package])}")
    log_patches(project, spec)


def patchset(
    repo: Annotated[Path, typer.Argument(help="Git repository of the patchset, on its branch.")] = Path(),
    package: Annotated[
        str | None, typer.Option(help="Package of the patchset. Guessed from the name of the repository by default.")
    ] = None,
    base: Annotated[
        str | None, typer.Option(help="Commit the patches start from; the tag of the package's version by default.")
    ] = None,
    first: Annotated[int, typer.Option(help="Number of the first patch, as in Patch1000.")] = 1000,
    adopt: Annotated[
        bool,
        typer.Option(
            "--adopt",
            help="Replace the patches of the spec with the subjects of the commits, of other authors or dates too.",
        ),
    ] = False,
    changelog: Annotated[
        bool,
        typer.Option(
            "--changelog/--no-changelog",
            help="List the patches added, removed and updated since the branch the checkout forks from in the latest "
            "changelog entry, unless it is the one of that branch: xcraft bump makes a new one.",
        ),
    ] = True,
    bump: Annotated[
        bool,
        typer.Option(
            "--bump/--no-bump",
            help="When the latest changelog entry is the one of the branch the checkout forks from, released, bump the "
            "release, like xcraft bump, for a new entry listing the patches changed; --no-bump lists nothing then.",
        ),
    ] = True,
    message: Annotated[
        str,
        typer.Option(
            "--message", "-m", help="Summary of the changelog entry of a bump; empty, to fill in, by default."
        ),
    ] = "",
) -> None:
    """Replace the patches of a package with the commits of a git branch since its --base.

    The first time, the patches of the spec exported from these commits before are replaced: those of the same subjects,
    authors and dates. The patches added, removed and updated since the branch the checkout forks from are listed in
    the latest changelog entry, or in a new one, of a bumped release, when it is the one of that branch, released.

    Run it in the repository of the patchset, on its branch.
    """
    if message and not (bump and changelog):
        msg = "--message is the summary of the changelog entry of a bump: not with --no-bump nor --no-changelog"
        raise typer.BadParameter(msg)
    project = Project.find()
    dirs = project.package_dirs
    name = repo_name(repo)
    # the specs parsed only when the name of the repository is not the one of a package directory
    if not (package := package or (name if name in dirs else guess_package(name, project.parsed))):
        msg = f"no package matches the repository {name}, give it with --package"
        raise typer.BadParameter(msg)
    if package not in dirs:
        msg = f"unknown package: {package}"
        raise typer.BadParameter(msg)
    if not base:
        if not (binaries := specs.parse(project, [dirs[package]])[package].binaries):
            msg = f"the spec of {package} cannot be parsed: give the base of the patchset with --base"
            raise typer.BadParameter(msg)
        base = guess_base(repo, binaries[0].evr.split(":")[-1].rsplit("-", 1)[0])
    # like any edit of the package: the builds hash what they stage; checked as rpm expands it, see check_applied()
    spec = main_spec(dirs[package])
    result = update_patchset(dirs[package], spec, repo, base, first, adopt=adopt, project=project)
    console.print(
        f"[bold]{package}[/]: patchset from {escape(base)}, {len(result.added)} added, {len(result.removed)} removed, "
        f"{len(result.updated)} updated"
    )
    if result.replaced:
        console.print(f"replaced {len(result.replaced)} previous exports of the same commits:")
        for patch in result.replaced:
            console.print(f"  {patch}", markup=False)
    if changelog:
        _log_patches(project, package, spec, repo, bump=bump, message=message)
