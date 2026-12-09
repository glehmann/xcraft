"""xcraft clean."""

from __future__ import annotations

import math
import os
import subprocess
import time
from contextlib import nullcontext
from typing import Annotated

import typer

from xcraft.buildenv import pinned
from xcraft.buildenv.container import checkout_images, checkout_repositories
from xcraft.builds import clean as cleaner
from xcraft.builds.cache import cache_keys
from xcraft.builds.devbuilds import built_dev_suffixes
from xcraft.commands import Arch, Local, Maintenance, package_argument, prepared_project
from xcraft.display import activity, amount, console, warn
from xcraft.distribution.iso import checkout_iso_keys
from xcraft.machines import builders
from xcraft.project import Project

_ALSO, _RETENTION = "Additional cleanup", "Retention"


def _shared(project: Project, used_since: float, *, dry_run: bool) -> dict[str, list[str]]:
    """Return the images and the repositories of pinned packages of the machine to remove, removed unless `dry_run`."""
    images = cleaner.other_images(checkout_images(project), used_since)
    untagged = cleaner.untagged_images(used_since)
    repos = pinned.other_repositories(checkout_repositories(project), used_since)
    if not dry_run:
        images, untagged = cleaner.remove_images(images), cleaner.remove_images(untagged)
        pinned.remove_repositories(repos)
    removed = {"image tags": images, "untagged images": untagged, "pinned repositories": repos}
    return {what: names for what, names in removed.items() if names}


def clean(
    packages: Annotated[list[str] | None, package_argument("Packages to clean, all by default.")] = None,
    current_builds: Annotated[
        bool,
        typer.Option(
            "--current-builds",
            help="Also remove the current builds. --keep-days still keeps the outdated ones used recently.",
            rich_help_panel=_ALSO,
        ),
    ] = False,
    ccache: Annotated[
        bool, typer.Option("--ccache", help="Also remove the compiler caches.", rich_help_panel=_ALSO)
    ] = False,
    dune_cache: Annotated[
        bool, typer.Option("--dune-cache", help="Also remove the caches of dune.", rich_help_panel=_ALSO)
    ] = False,
    unused_sources: Annotated[
        bool,
        typer.Option(
            "--unused-sources",
            help="Also remove the source archives no package of this checkout references. Applies to the whole "
            "checkout, even when packages are given. Archives of other branches may exist only here: push them first, "
            "see xcraft push sources.",
            rich_help_panel=_ALSO,
        ),
    ] = False,
    shared: Annotated[
        bool,
        typer.Option(
            "--shared",
            help="Also remove the machine-wide build environment images and pinned-package repositories this checkout "
            "does not need, and the images xcraft built which lost their tag. Other checkouts make theirs again when "
            "needed, and their running commands may fail.",
            rich_help_panel=_ALSO,
        ),
    ] = False,
    keep_days: Annotated[
        float | None,
        typer.Option(
            "--keep-days",
            metavar="DAYS",
            min=0,
            help="Keep the outdated builds, ISOs, metadata and source archives used in the last DAYS days, like those "
            "of other branches. With --shared, also keep the images built, and the pinned-package repositories used, "
            "in the last DAYS days. The rest is removed whatever its age.",
            show_default=False,
            rich_help_panel=_RETENTION,
        ),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Only show what would be removed.")] = False,
    arch: Arch = None,
    local: Local = False,
    _maintenance: Maintenance = None,
) -> None:
    """Remove build trees and outdated cached data, whatever its age without --keep-days.

    Package names limit the cleanup to their build trees and outdated builds. Without package names, also clean the
    temporary files, outdated ISOs and metadata, results of checks, downloaded upstream packages, and logs of removed
    packages. Builds, ISOs and metadata are those of the --arch architecture only.

    Keep the current final and last-built development builds, the ISOs of the checkout, the source archives and the
    compiler caches, unless additional cleanup is requested.

    Then clean the builders the same way, in their copies of the checkout, for their architectures, unless --local: a
    builder out of reach is warned about.
    """
    project = prepared_project(packages, arch=arch, readonly=dry_run)
    names = packages or None
    keys = [cache_keys(project), cache_keys(project, built_dev_suffixes(project))]  # the development ones as last built
    isos = checkout_iso_keys(project, os.environ.get("XCRAFT_DEV") or "dev")
    used_since = math.inf if keep_days is None else time.time() - keep_days * 86400
    with nullcontext() if dry_run else project.sole_use(), activity("cleaning"):
        removal = cleaner.routine_removal(
            project, keys, names, isos=isos, current=current_builds, used_since=used_since
        )
        for cache, wanted in (("ccache", ccache), ("dune-cache", dune_cache)):
            removal |= cleaner.caches_removal(project, cache, names) if wanted else {}
        removal |= cleaner.sources_removal(project, used_since) if unused_sources else {}
        size = cleaner.freed([p for paths in removal.values() for p in paths])
        if not dry_run:
            cleaner.remove(project, removal)
        removed = {**removal, **(_shared(project, used_since, dry_run=dry_run) if shared else {})}
    width = max((len(what) for what in removed), default=0)
    for what, items in removed.items():
        console.print(f"{what:<{width}} {len(items):>6} {'to remove' if dry_run else 'removed'}")
    console.print(f"{'would free' if dry_run else 'freed'} {amount(size)} in .xcraft/")
    # the repositories xcraft repo made, which clean leaves alone, keep the files of builds
    if kept := cleaner.repos_disk_usage(project):
        console.print(f"{amount(kept)} more would be freed without the repositories of xcraft repo, in repo*/")
    if local:
        return
    flags = [
        f for f, wanted in (
            ("--current-builds", current_builds), ("--ccache", ccache), ("--dune-cache", dune_cache),
            ("--unused-sources", unused_sources), ("--shared", shared), ("--dry-run", dry_run),
        ) if wanted
    ]  # fmt: skip
    flags += [] if keep_days is None else ["--keep-days", str(keep_days)]
    failed = 0
    for builder_arch, host in sorted(builders.builders().items()):
        console.print(f"[bold]on the builder {host}, of {builder_arch}:[/]")
        try:
            failed |= builders.clean(project, host, [*(packages or []), *flags, "--arch", builder_arch, "--local"])
        except (builders.BuilderError, subprocess.CalledProcessError) as e:
            warn(f"the builder {host} was not cleaned: {e}")
    if failed:
        raise typer.Exit(1)
