"""xcraft patchset."""

from __future__ import annotations

import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.commands import package_of_repo
from xcraft.display import console, hint
from xcraft.packaging import release, specs
from xcraft.packaging.patchset import guess_base, log_patches, update_patchset
from xcraft.packaging.specs import main_spec
from xcraft.project import Project


def _log_patches(project: Project, package: str, spec: Path, repo: Path, *, bump: bool, message: str) -> None:
    """List the patches changed in the latest changelog entry of `spec`, or in a new one with `bump` when it is
    released, or else hint at it.
    """
    if log_patches(project, spec) is not False:
        return
    if not bump:
        hint(
            "the patches are not listed in the changelog, whose latest entry is released: list them in a new one with ",
            shlex.join(["xcraft", "patchset", str(repo), "--package", package]),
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
    repo: Annotated[Path, typer.Argument(help="Git repository with the patch branch checked out.")] = Path(),
    package: Annotated[
        str | None, typer.Option(help="Set the package name. Defaults to the name inferred from the repository.")
    ] = None,
    base: Annotated[
        str | None, typer.Option(help="Export commits after this revision. Defaults to the package version tag.")
    ] = None,
    first: Annotated[int, typer.Option(help="Set the first patch number, for example 1000 for Patch1000.")] = 1000,
    adopt: Annotated[
        bool,
        typer.Option(
            "--adopt",
            help="Replace patches with matching subjects even if the authors or dates differ.",
        ),
    ] = False,
    changelog: Annotated[
        bool,
        typer.Option(
            "--changelog/--no-changelog",
            help="Record added, removed and updated patches in the changelog.",
        ),
    ] = True,
    bump: Annotated[
        bool,
        typer.Option(
            "--bump/--no-bump",
            help="Bump the release when the latest entry comes from the branch this checkout forks from. In that "
            "case, --no-bump leaves the changelog unchanged.",
        ),
    ] = True,
    message: Annotated[
        str,
        typer.Option(
            "--message",
            "-m",
            help="Set the summary for a new changelog entry. Defaults to an empty line. Not with --no-bump or "
            "--no-changelog.",
        ),
    ] = "",
) -> None:
    """Update a package's patches from the current Git branch.

    Run this in the patch repository or specify its path. xcraft exports commits from the base revision to HEAD. On
    the first run, it replaces existing patches that match a commit's subject, author and date.

    By default, xcraft lists patch changes since the branch point in the latest changelog entry. If that entry is
    the one from the branch this checkout forks from, xcraft bumps the release and creates a new entry.
    """
    if message and not (bump and changelog):
        omit = " and ".join(opt for opt, enabled in [("--no-bump", bump), ("--no-changelog", changelog)] if not enabled)
        msg = f"--message needs a new changelog entry. Remove {omit}."
        raise typer.BadParameter(msg)
    project = Project.find()
    pkg_dir = project.package_dirs[package := package_of_repo(project, repo, package)]
    if not base:
        if not (binaries := specs.parse(project, [pkg_dir])[package].binaries):
            msg = f"The spec for {package} could not be parsed. Specify the starting revision with --base."
            raise typer.BadParameter(msg)
        base = guess_base(repo, binaries[0].evr.split(":")[-1].rsplit("-", 1)[0])
    # like any edit of the package: the builds hash what they stage; checked as rpm expands it, see _check_applied()
    spec = main_spec(pkg_dir)
    result = update_patchset(pkg_dir, spec, repo, base, first, adopt=adopt, project=project)
    console.print(
        f"[bold]{package}[/]: patchset from {escape(base)}, {len(result.added)} added, {len(result.removed)} removed, "
        f"{len(result.updated)} updated"
    )
    if result.replaced:
        console.print(f"Replaced {len(result.replaced)} earlier exports of the same commits:")
        for patch in result.replaced:
            console.print(f"  {patch}", markup=False)
    if changelog:
        _log_patches(project, package, spec, repo, bump=bump, message=message)
