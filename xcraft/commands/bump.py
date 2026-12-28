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
    packages: Annotated[list[str], package_argument("Packages to update. With --version, specify exactly one.")],
    message: Annotated[
        str,
        typer.Option(
            "--message",
            "-m",
            help='Set the changelog text. Defaults to "Update to <version>" with --version. Otherwise, fill in '
            "the blank entry in the spec.",
            show_default=False,
        ),
    ] = "",
    version: Annotated[
        str,
        typer.Option(
            "--version",
            help="Set a newer version for the package and its same_version group.",
            show_default=False,
        ),
    ] = "",
    buffers: Buffers = False,
) -> None:
    """Bump an RPM release or version and update the changelog.

    xcraft uses your Git identity for the changelog. On a preview branch, the first bump adds a component to the
    release on master, for example 1.1.12 becomes 1.1.12.1.

    With --version, xcraft also updates packages in the same_version group in xcraft.toml. Each Source0 must be a
    URL. xcraft downloads the archives and updates their checksums.

    With --version, xcraft resets the release to 1 if the epoch-version increases for every continuing binary. If
    any stay the same, it bumps the release. A decrease fails the update.
    """
    if version and len(packages) != 1:
        msg = "Specify exactly one package with --version."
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
                    warn(
                        f"{name} was already bumped to {release.evr(before[name])} on this branch. "
                        "Continuing with another bump."
                    )
                    hint(
                        "Normally, bump each package once per branch. For later edits, add a line to the existing "
                        "changelog entry."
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
            hint("After building, share the new source archives with ", f"xcraft push sources {' '.join(names)}")
    if buffers:
        write_buffers(files)
