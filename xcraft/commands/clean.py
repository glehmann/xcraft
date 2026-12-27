"""xcraft clean."""

from __future__ import annotations

import math
import os
import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Annotated

import typer

from xcraft.buildenv import pinned
from xcraft.buildenv.container import checkout_images, checkout_repositories
from xcraft.builds import clean as cleaner
from xcraft.builds.cache import cache_keys
from xcraft.builds.devbuilds import built_dev_suffixes
from xcraft.commands import Arch, Local, package_argument, prepared_project
from xcraft.display import activity, amount, console, warn
from xcraft.distribution.iso import checkout_iso_keys
from xcraft.distribution.prune import GRACE
from xcraft.machines import builders
from xcraft.process import freed_by

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project


SHARED = "XCRAFT_CLEAN_SHARED"
"""The variable which, set to 0, keeps the images and the pinned repositories of the machine: for the tests of xcraft,
whose checkouts share them with the developer's."""


def _shared(
    project: Project, retention: cleaner.Retention, *, dry_run: bool
) -> tuple[dict[str, list[str]], dict[str, int]]:
    """Return the images, the repositories of pinned packages and the pinned packages of no repository of the machine
    to remove, removed unless `dry_run`, and the disk usage of the repositories and packages.
    """
    images = cleaner.other_images(checkout_images(project), retention)
    untagged = cleaner.untagged_images(retention)
    repos = pinned.other_repositories(checkout_repositories(project), retention.since)
    if dry_run:
        sizes, _ = freed_by(pinned_removal := pinned.repositories_removal(repos, retention.since))
    else:
        images, untagged = cleaner.remove_images(images), cleaner.remove_images(untagged)
        pinned_removal, sizes = pinned.remove_repositories(repos, retention.since)
        cleaner.forget_removed_images()
    removed = {
        "images": images,
        "untagged images": untagged,
        # the repositories, rather than the RPMs they leave to no repository, counted with them
        "pinned repositories": [p.name for p in pinned_removal["pinned repositories"] if p.parent.name == "repos"],
        "pinned packages": [p.name for p in pinned_removal["pinned packages"]],
    }
    return {what: names for what, names in removed.items() if names}, sizes


def _policy(keep_days: float, *, reset: bool) -> str:
    if reset:
        return "Removing the current builds, ISOs and metadata too, and files whatever their age."
    since = f", and files used in the last {keep_days:g} days" if keep_days else ""
    return f"Keeping current builds, ISOs and metadata{since}."


def _show(
    policy: str,
    removal: dict[str, list[Path]],
    shared: dict[str, list[str]],
    sizes: dict[str, int],
    size: int,
    *,
    heading: str | None,
    dry_run: bool,
) -> None:
    """Show the `policy`, then what was removed, or would be with `dry_run`, by what it is, the largest first, and the
    space freed. The size of the images is unknown: podman shares their layers.
    """
    console.print(policy)
    if heading:
        console.print(f"\n{heading}")
    found = {what: len(items) for what, items in [*removal.items(), *shared.items()]}
    width = max((len(what) for what in found), default=0)
    for what, count in sorted(found.items(), key=lambda item: -sizes.get(item[0], -1)):
        shown = amount(sizes[what]) if what in sizes else "unknown"
        console.print(f"  {what[0].upper()}{what[1:]:<{width - 1}} {count:>6} {shown:>12}")
    at_least = "at least " if found.keys() - sizes.keys() else ""
    console.print(f"\n  {'Would free' if dry_run else 'Freed'} {at_least}{amount(size)}")


def clean(
    packages: Annotated[list[str] | None, package_argument("Packages to clean, all by default.")] = None,
    keep_days: Annotated[
        float | None,
        typer.Option(
            "--keep-days",
            metavar="DAYS",
            min=0,
            help=f"Keep files used in the last DAYS days. Use 0 to ignore age. [default: {GRACE}]",
            show_default=False,
        ),
    ] = None,
    reset: Annotated[
        bool,
        typer.Option(
            "--reset", help="Like --keep-days 0, but also remove current builds, ISOs and metadata within the scope."
        ),
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", "-n", help="Show what would be removed and how much space it would free.")
    ] = False,
    arch: Arch = None,
    local: Local = False,
) -> None:
    """Free disk space by removing unused files and caches.

    Keep current builds, ISOs and metadata, and files used in the last 15 days. Recent build trees stay, even large
    ones. By default, remove compiler caches and their entries, unused images and unused pinned repositories after 15
    days. The next build may take longer. Unused source archives go only when the remote storage has them.

    Clean the host architecture by default. Unless --local, also clean each builder for its own architecture. Package
    names limit cleanup to those packages: their build trees, builds and compiler caches.

    When the disk of a builder is full, first remove there the RPMs dnf downloaded, then the least recently used build
    trees and compiler caches, whatever their age and package, until there is enough room to clean it.
    """
    if reset and keep_days:
        msg = "--reset removes files whatever their age, so --keep-days can't keep any"
        raise typer.BadParameter(msg, param_hint="--keep-days")
    days = 0 if reset else GRACE if keep_days is None else keep_days
    project = prepared_project(packages, arch=arch, excluded=True, readonly=dry_run)
    names = packages or None
    keys = [cache_keys(project), cache_keys(project, built_dev_suffixes(project))]  # the development ones as last built
    isos = checkout_iso_keys(project, os.environ.get("XCRAFT_DEV") or "dev")
    retention = cleaner.Retention(time.time() - days * 86400 if days else math.inf, record=not dry_run)
    kept_sources = 0
    with nullcontext() if dry_run else project.sole_use(), activity("cleaning"):
        removal = cleaner.routine_removal(project, keys, names, isos=isos, current=reset, retention=retention)
        if names is None:
            sources, kept_sources = cleaner.sources_removal(project, retention.since)
            removal |= sources
        sizes, size = freed_by(removal)
        if not dry_run:
            cleaner.remove(project, removal)
        machine = names is None and os.environ.get(SHARED) != "0"
        shared, shared_sizes = _shared(project, retention, dry_run=dry_run) if machine else ({}, {})
    builders_cleaned = {} if local else builders.builders()
    _show(
        _policy(days, reset=reset),
        removal,
        shared,
        sizes | shared_sizes,
        size + sum(shared_sizes.values()),
        heading="Local" if builders_cleaned else None,
        dry_run=dry_run,
    )
    if kept_sources:
        console.print(f"Kept {kept_sources} unused source archives that could not be confirmed available remotely.")
    # the repositories xcraft repo made, which clean leaves alone, keep the files of builds
    if kept := cleaner.repos_disk_usage(project):
        console.print(f"{amount(kept)} more would be freed without the repositories of xcraft repo, in repo*/")
    flags = [*(["--reset"] if reset else []), *(["--dry-run"] if dry_run else [])]
    flags += [] if keep_days is None else ["--keep-days", str(keep_days)]
    failed = 0
    for builder_arch, host in sorted(builders_cleaned.items()):
        console.print(f"\n[bold]Builder {host} ({builder_arch})[/]")
        try:
            args = [*(packages or []), *flags, "--arch", builder_arch, "--local"]
            failed |= builders.clean(project, host, args, shared=os.environ.get(SHARED) != "0")
        except builders.BuilderError as e:
            warn(f"the builder {host} was not cleaned: {e}")
    if failed:
        raise typer.Exit(1)
