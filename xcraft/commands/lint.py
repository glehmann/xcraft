"""xcraft lint."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from xcraft.builds import buildkey
from xcraft.builds import lint as linter
from xcraft.builds.cache import cached_build
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import (
    Arch,
    Dev,
    Final,
    Maintenance,
    dev_ident,
    package_argument,
    prepared_project,
    unprepared_project,
)
from xcraft.display import console

Spec = Annotated[
    list[Path] | None,
    typer.Option(
        "--spec",
        help="Lint only this spec, of a package, as it is on disk, without the builds, nor resolving the packages: "
        "for the scripts and the hooks, see docs/builds.md. Repeat it for several specs.",
        show_default=False,
    ),
]


def _lint_specs(specs: list[Path], arch: str | None) -> None:
    """Show what rpmlint finds in `specs` only, the specs of packages, and fail on errors."""
    project = unprepared_project(arch=arch)
    dirs = {d.resolve(): n for n, d in project.package_dirs.items()}
    if outside := [str(s) for s in specs if s.resolve().parent not in dirs]:
        msg = f"{', '.join(outside)} {'is' if len(outside) == 1 else 'are'} not in the directory of a package"
        raise typer.BadParameter(msg)
    files: dict[str, list[Path]] = {}
    for s in dict.fromkeys(s.resolve() for s in specs):
        files.setdefault(dirs[s.parent], []).append(s)
    show = f"linting {specs[0].name}" if len(specs) == 1 else "linting the specs"
    if any(linter.findings(project, files, show=show, tag=False).values()):
        raise typer.Exit(1)


def lint(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Packages to lint, all by default.")] = None,
    dev: Dev = None,
    final: Final = False,
    arch: Arch = None,
    spec: Spec = None,
    _maintenance: Maintenance = None,
) -> None:
    """Lint the specs of packages, all by default, and their built binary packages, with rpmlint and Fedora's rules;
    fail on errors, and on the specs that cannot be parsed.

    The binary packages are those of the development builds, unless --final, see --dev.

    The configuration is in lint/: rpmlint.toml for all the packages, and <package>.rpmlintrc for the filters of one,
    after those of its upstream rpmlintrc files, in its directory.
    """
    if spec:
        if packages or final:  # not --dev, which the environment may set
            msg = "--spec lints RPM specs only. Remove the package arguments and --final."
            raise typer.BadParameter(msg)
        _lint_specs(spec, arch)
        return
    ident = dev_ident(ctx, dev, final=final)
    project = prepared_project(packages, arch=arch)
    keys = dev_keys(project, ident, buildkey.directories(project))[0]
    names = sorted(set(packages or project.packages))
    if broken := [n for n in names if project.packages[n].error]:
        console.print(f"[red]specs that cannot be parsed[/]: {', '.join(broken)}")
    files, unbuilt = {}, []
    for name in (n for n in names if n not in broken):
        build = cached_build(project, name, keys[name])
        files[name] = [linter.spec(project, name), *(linter.binaries(build / "RPMS") if build.exists() else [])]
        if not build.exists():
            unbuilt.append(name)
    found = linter.findings(project, files, show="linting")
    if unbuilt:
        console.print(f"[dim]no builds available; linted only the specs for: {', '.join(unbuilt)}[/]")
    if failed := [n for n, failed in found.items() if failed]:
        console.print(f"[bold red]✗[/] errors in {', '.join(failed)}")
    if failed or broken:
        raise typer.Exit(1)
    console.print(f"[bold green]✓[/] {len(found)} packages linted, without errors")
