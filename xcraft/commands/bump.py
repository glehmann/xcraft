"""xcraft bump."""

from __future__ import annotations

import contextlib
import sys
from datetime import UTC, datetime
from typing import Annotated

import typer

from xcraft.commands import Buffers, package_argument, prepared_project, read_buffers, write_buffers
from xcraft.display import console, hint, warn
from xcraft.packaging import release
from xcraft.packaging.specs import load_packages, main_spec
from xcraft.project import write_atomically


def bump(
    packages: Annotated[list[str], package_argument("Packages to bump, one only with --version.")],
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
            "of their Source0, which must be a URL, downloaded. Their release is reset to 1 when the epoch and version "
            "of all their binaries advance, and bumped when some keep theirs.",
            show_default=False,
        ),
    ] = "",
    buffers: Buffers = False,
) -> None:
    """Increase the release of packages, or update them to a new --version, with a changelog entry by the git user. On a
    preview, the first bump of a package adds a sub-number to master's release, like 1.1.12.1.
    """
    if version and len(packages) != 1:
        msg = "--version needs one package"
        raise typer.BadParameter(msg)
    texts = read_buffers() if buffers else {}
    with contextlib.redirect_stdout(sys.stderr) if buffers else contextlib.nullcontext():
        project = prepared_project(packages, excluded=True)
        before = load_packages(project, texts) if texts else project.parsed
        with project.exclusive():
            if version:
                names = release.same_version(project.config.same_version, packages[0])
                release.check_version(before, names, version)
            else:
                names = sorted(packages)
            for name in names:
                spec = main_spec(project.package_dirs[name])
                if release.bumped(project, spec, texts.get(spec.resolve())):
                    warn(f"{name} was already bumped in this branch, to {release.evr(before[name])}")
                    hint(
                        "a branch bumps each package once: for the next changes, add a line to the changelog entry of "
                        "that bump rather than bumping again"
                    )
            files, after = release.updated_files(
                project,
                before,
                names,
                version=version,
                author=release.author(project),
                message=message or (f"Update to {version}" if version else ""),
                day=datetime.now(UTC).date(),
                texts=texts,
            )
            for path, text in [] if buffers else files.items():
                write_atomically(path, text)
            for package in names:
                console.print(f"[bold]{package}[/]: {release.evr(before[package])} -> {release.evr(after[package])}")
        if version:
            hint("once built, share the new archives with ", f"xcraft push sources {' '.join(names)}")
    if buffers:
        write_buffers(files)
