"""xcraft patchset."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.display import console, hint
from xcraft.packaging import specs
from xcraft.packaging.patchset import guess_base, guess_package, repo_name, update_patchset
from xcraft.packaging.specs import main_spec
from xcraft.project import Project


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
) -> None:
    """Replace the patches of a package with the commits of a git branch since its --base.

    The first time, the patches of the spec exported from these commits before are replaced: those of the same subjects,
    authors and dates. The patches added, removed and updated are listed in the latest changelog entry, with those it
    lists already.

    Run it in the repository of the patchset, on its branch.
    """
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
    result = update_patchset(
        dirs[package], main_spec(dirs[package]), repo, base, first, adopt=adopt, changelog=changelog, project=project
    )
    console.print(
        f"[bold]{package}[/]: patchset from {escape(base)}, {len(result.added)} added, {len(result.removed)} removed, "
        f"{len(result.updated)} updated"
    )
    if result.replaced:
        console.print(f"replaced {len(result.replaced)} previous exports of the same commits:")
        for patch in result.replaced:
            console.print(f"  {patch}", markup=False)
    if result.unlogged:
        hint(
            "the patches are not listed in the changelog, whose latest entry is released: list them in a new one with ",
            f"xcraft bump {package}",
            " then xcraft patchset again",
        )
