"""xcraft bump."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

import typer

from xcraft.commands import package_argument, prepared_project
from xcraft.display import console, hint
from xcraft.packaging import release
from xcraft.process import git


def bump(
    packages: Annotated[list[str] | None, package_argument("Packages to bump.")] = None,
    message: Annotated[
        str,
        typer.Option(
            "--message",
            "-m",
            help="Changelog entry: Update to <version> with --version by default; otherwise empty, to fill in the "
            "spec.",
            show_default=False,
        ),
    ] = "",
    version: Annotated[
        str,
        typer.Option(
            "--version",
            help="New version, also given to the packages of its same_version group in xcraft.toml, with the archive "
            "of their Source0, which must be a URL, downloaded, and their release reset to 1.",
            show_default=False,
        ),
    ] = "",
) -> None:
    """Increase the release of packages, or update them to a new --version, with a changelog entry by the git user."""
    if not packages:
        msg = "no package given"
        raise typer.BadParameter(msg)
    if version and len(packages) != 1:
        msg = "--version needs one package"
        raise typer.BadParameter(msg)
    project = prepared_project(packages, excluded=True)
    before = project.parsed
    name, email = (git("-C", str(project.root), "config", key) for key in ("user.name", "user.email"))
    author = f"{name} <{email}>"
    with project.exclusive():
        if version:
            names = release.same_version(project.config.same_version, packages[0])
            release.check_version(before, names, version)
        else:
            names = sorted(packages)
        message = message or (f"Update to {version}" if version else "")
        after = release.update_specs(
            project, before, names, version=version, author=author, message=message, day=datetime.now(UTC).date()
        )
        for package in names:
            console.print(f"[bold]{package}[/]: {release.evr(before[package])} -> {release.evr(after[package])}")
    if version:
        hint("once built, share the new archives with ", f"xcraft push sources {' '.join(names)}")
