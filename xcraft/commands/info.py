"""xcraft info."""

from __future__ import annotations

import shlex
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape
from rich.table import Table

from xcraft.buildenv import repodata
from xcraft.builds.cache import (
    NOCHECK,
    REPODATA,
    build_duration,
    build_repodata,
    cached_build,
    cached_builds,
    is_dev_build,
)
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import Arch, Dev, Final, dev_ident, package_argument, prepared_project
from xcraft.display import amount, console, duration, print_wide
from xcraft.packages import is_debug
from xcraft.signing import dev_signer

if TYPE_CHECKING:
    from xcraft.project import Project


def _entries(build: Path) -> dict[str, repodata.Entry]:
    """Return the metadata of the packages of `build`, by path in it: none for the builds of older xcraft versions."""
    if not (build / REPODATA).exists():
        return {}
    return {repodata.location(e): e for e in build_repodata((build / REPODATA).read_bytes()).values()}


def _version(build: Path, entries: dict[str, repodata.Entry]) -> str:
    """Return the epoch-version-release of `build`, without the epoch when its metadata is missing."""
    source = next(build.glob("SRPMS/*.src.rpm"), None)
    if source is None:
        return "unknown"
    entry = entries.get(source.relative_to(build).as_posix())
    return repodata.nevra(entry)[1] if entry else "-".join(source.name.removesuffix(".src.rpm").rsplit("-", 2)[1:])


def _built(entries: dict[str, repodata.Entry]) -> str:
    """Return when the packages of `entries` were built, in the local time."""
    times = [time for entry in entries.values() if (time := repodata.build_time(entry))]
    return f"{datetime.fromtimestamp(min(times)):%Y-%m-%d %H:%M:%S}" if times else "unknown"  # noqa: DTZ006, local


def _took(build: Path) -> str:
    return duration(seconds) if (seconds := build_duration(build)) is not None else "unknown"


def _whose(project: Project, fingerprint: str) -> str:
    """Return whose the key `fingerprint` is, as the project knows it."""
    if (own := dev_signer(project)) and own.key == fingerprint:
        return "yours"
    trusting = [name for name, storage in project.config.remote.items() if fingerprint in storage.trusted_keys]
    return f"trusted for the {' and '.join(trusting)} storage" if trusting else "not trusted"


def _kind(build: Path) -> str:
    """Return whether `build` is a development or a final one, and without the tests of its spec."""
    return f"{'development' if is_dev_build(build.name) else 'final'}{', unchecked' * (build / NOCHECK).exists()}"


def _show(project: Project, build: Path) -> None:
    """Show `build`, then its source, binary and debug packages."""
    entries, fingerprint = _entries(build), build.parents[2].name

    def show(field: str, value: str) -> None:
        console.print(f"[cyan]{field:<12}[/]  {value}", soft_wrap=True, highlight=False)

    for field, value in {
        "version": _version(build, entries),
        "build": _kind(build),
        "key": build.name,
        "architecture": project.arch,
        "built": f"{_built(entries)}, in {_took(build)}",
        "signed by": f"{fingerprint}, {_whose(project, fingerprint)}",
        "directory": str(build.relative_to(Path.cwd()) if build.is_relative_to(Path.cwd()) else build),
    }.items():
        show(field, escape(value))
    packages: dict[str, list[Path]] = {"source": sorted(build.glob("SRPMS/*.rpm")), "binaries": [], "debug": []}
    for rpm in sorted(build.glob("RPMS/**/*.rpm"), key=lambda p: p.name):
        packages["debug" if is_debug(rpm.name.rsplit("-", 2)[0]) else "binaries"].append(rpm)
    width = max((len(rpm.name) for rpms in packages.values() for rpm in rpms), default=0)
    source = next(("-".join(rpm.name.removesuffix(".src.rpm").rsplit("-", 2)[1:]) for rpm in packages["source"]), None)
    for kind, rpms in packages.items():
        for i, rpm in enumerate(rpms):
            name = escape(rpm.name.ljust(width))
            if source:  # so that the versions which differ from the source's stand out
                name = name.replace(f"-{source}.", f"-[dim]{source}[/].")
            show("" if i else kind, f"{name}  [dim]{amount(rpm.stat().st_size):>8}[/]")


def info(
    ctx: typer.Context,
    package: Annotated[str, package_argument("Package name.")],
    every: Annotated[
        bool, typer.Option("--all", help="List cached builds by build log modification time, newest first.")
    ] = False,
    dev: Dev = None,
    final: Final = False,
    arch: Arch = None,
) -> None:
    """Show build details or compare cached builds of a package.

    The default view shows the current cached build, including fetched builds. It lists the version, build key,
    build time, duration, signing key and RPMs.
    """
    project = prepared_project([package], arch=arch, readonly=True)
    builds = [build for build in cached_builds(project, package) if not build.name.startswith(".")]
    if project.packages[package].error:
        current = None
    else:
        key = dev_keys(project, dev_ident(ctx, dev, final=final))[0][package]
        current = cached_build(project, package, key)
    if not every:
        if current not in builds:
            msg = f"{package}: no current build in the local cache."
            if builds:
                args = ["xcraft", "info", package, "--all"]
                if arch:
                    args.extend(["--arch", arch])
                if final:
                    args.append("--final")
                elif dev:
                    args.extend(["--dev", dev])
                msg += f" To see other cached builds, run {shlex.join(args)}"
            raise RuntimeError(msg)
        _show(project, current)
        return
    if not builds:
        msg = f"{package}: no builds in the local cache."
        raise RuntimeError(msg)
    shown = {build: _entries(build) for build in builds}
    # by their logs, which the builds without metadata have too
    builds.sort(key=lambda b: (b / "build.log").stat().st_mtime if (b / "build.log").exists() else 0, reverse=True)
    table = Table("version", "built", "took", "build", "signed by", "", box=None, pad_edge=False, header_style="bold")
    for build in builds:
        fingerprint = build.parents[2].name
        table.add_row(
            escape(_version(build, shown[build])),
            _built(shown[build]),
            _took(build),
            _kind(build),
            f"{fingerprint[-16:]}, {_whose(project, fingerprint)}",
            "[green]current[/]" if build == current else "",
        )
    print_wide(table)
