"""xcraft lint."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from xcraft.builds import lint as linter
from xcraft.builds.cache import cached_build
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import (
    Arch,
    Dev,
    Final,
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
        help="Check only the spec of a package on disk. Skip dependency resolution and binary checks. Repeat for "
        "multiple specs. Useful in hooks.",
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
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    dev: Dev = None,
    final: Final = False,
    arch: Arch = None,
    spec: Spec = None,
) -> None:
    """Check RPM specs and available binary packages with rpmlint.

    xcraft uses Fedora rules and exits with an error if a spec fails to parse or rpmlint reports errors. By default,
    it checks development builds for changed packages.

    Set project rules in lint/rpmlint.toml. Package filters in lint/<package>.rpmlintrc apply after the package's
    upstream filters. See docs/builds.md.
    """
    if spec:
        if packages or final:  # not --dev, which the environment may set
            omit = " and ".join(arg for arg, given in [("package names", packages), ("--final", final)] if given)
            msg = f"--spec checks only the specified files. Omit {omit}."
            raise typer.BadParameter(msg)
        _lint_specs(spec, arch)
        return
    ident = dev_ident(ctx, dev, final=final)
    project = prepared_project(packages, arch=arch)
    keys = dev_keys(project, ident)[0]
    names = sorted(set(packages or project.packages))
    if broken := [n for n in names if project.packages[n].error]:
        console.print(f"[red]These specs could not be parsed[/]: {', '.join(broken)}")
    builds = {n: cached_build(project, n, keys[n]) for n in names if n not in broken}
    files = {n: [linter.spec(project, n), *linter.binaries(build / "RPMS")] for n, build in builds.items()}
    found = linter.findings(project, files, show="linting")
    if unbuilt := [n for n, build in builds.items() if not build.exists()]:
        console.print(f"[dim]No builds available for these packages. Checked their specs only: {', '.join(unbuilt)}[/]")
    if failed := [n for n, failed in found.items() if failed]:
        console.print(f"[bold red]✗[/] rpmlint errors in: {', '.join(failed)}")
    if failed or broken:
        raise typer.Exit(1)
    console.print(
        f"[bold green]✓[/] Checked {len(found)} {'package' if len(found) == 1 else 'packages'}. No errors found."
    )
