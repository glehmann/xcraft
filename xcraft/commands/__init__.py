"""The xcraft subcommands, one per module, and what they share."""

from __future__ import annotations

import re
from typing import Annotated

import typer

from xcraft import branches
from xcraft.buildenv import resolution
from xcraft.buildenv.lock import cached_lock
from xcraft.packaging import links
from xcraft.project import Project, Remote, StorageName
from xcraft.signing import Signer, SigningError, build_signer, dev_signer, key_signer, new_dev_key


def complete_package(incomplete: str) -> list[str]:
    """Return the packages starting with `incomplete`, for the shell completion."""
    try:
        # without waiting for xcraft clean, which leaves the packages and the lock
        return sorted(name for name in Project.find(use=False).package_dirs if name.startswith(incomplete))
    except (RuntimeError, OSError):
        return []


def complete_upstream(incomplete: str) -> list[str]:
    """Return the locked upstream packages starting with `incomplete`, source and binary names, for the shell
    completion.
    """
    try:
        lock = cached_lock(Project.find(use=False))
    except (RuntimeError, OSError, ValueError):
        return []
    names = {*lock.sources, *(name for pins in lock.binaries.values() for name in pins)}
    return sorted(name for name in names if name.startswith(incomplete))


Packages = Annotated[
    list[str] | None, typer.Argument(help="Packages.", show_default=False, autocompletion=complete_package)
]


OnePackage = Annotated[str, typer.Argument(help="Package.", show_default=False, autocompletion=complete_package)]


All = Annotated[bool, typer.Option("--all", help="All packages.")]


Key = Annotated[
    str | None,
    typer.Option(
        "--key",
        metavar="FINGERPRINT",
        envvar="XCRAFT_KEY",
        help="Sign with this GPG key instead of the default key, the builds too.",
    ),
]


To = Annotated[
    StorageName, typer.Option("--to", help="Storage to upload to: a remote of xcraft.toml, [remote.<name>].")
]


def complete_arch(incomplete: str) -> list[str]:
    """Return the architectures of the project starting with `incomplete`, for the shell completion."""
    try:
        return [p.arch for p in Project.find(use=False).all_platforms() if p.arch.startswith(incomplete)]
    except (RuntimeError, OSError):
        return []


Arch = Annotated[
    str | None,
    typer.Option(
        help="RPM architecture to work on, like aarch64. $XCRAFT_ARCH, or the host's, by default.",
        show_default=False,
        autocompletion=complete_arch,
    ),
]


def unprepared_project(names: list[str] | None = None, *, arch: str | None = None) -> Project:
    """Return the project, checking `names` are packages, without the lock or the specs, for the commands needing
    their directories only.
    """
    project = Project.find(arch)
    if unknown := sorted(set(names or []) - project.package_dirs.keys()):
        msg = f"unknown package(s): {', '.join(unknown)}"
        raise typer.BadParameter(msg)
    links.show(project)
    return project


def prepared_project(
    names: list[str] | None = None,
    *,
    locked: bool = False,
    arch: str | None = None,
    excluded: bool = False,
    readonly: bool = False,
) -> Project:
    """Return the project, with its packages and their build dependencies, checking `names` are packages built for its
    architecture, or not with `excluded`, once the lock has the upstream packages the builds need, which it may lock
    (see resolution.prepare()).

    With `locked`, the lock cannot change: it fails instead. With `readonly`, it changes in memory only, see
    Project.readonly.
    """
    project = unprepared_project(names, arch=arch)  # before preparing, which may run containers
    project.frozen, project.readonly = locked, readonly
    resolution.prepare(project)
    if not excluded and (others := sorted(set(names or []) - project.packages.keys())):
        msg = f"not built for {project.arch}, which their specs exclude: {', '.join(others)}"
        raise typer.BadParameter(msg)
    return project


def remote_storage(project: Project, to: StorageName = "main", *, write: bool = True) -> Remote:
    """Return the remote storage of the project, which the command needs, to `write` to it: only the private one on an
    embargo branch, for nothing under embargo to go to the others.
    """
    if write and to != "private" and branches.embargoed(project):
        msg = f"on an embargo branch, nothing goes to the {to} remote storage: --to private"
        raise typer.BadParameter(msg)
    if not (storage := project.config.remote.get(to)):
        msg = f"no {to} remote storage: see [remote.{to}] in xcraft.toml"
        raise typer.BadParameter(msg)
    return storage


Dev = Annotated[
    str | None,
    typer.Option(
        "--dev",
        metavar="ID",
        envvar="XCRAFT_DEV",
        help="Identifier of the development builds: of the packages whose build ID is not the main branch's, as "
        "<release>+b<n>~<counter>.ID. dev by default.",
        show_default=False,
    ),
]


Jobs = Annotated[
    int | None,
    typer.Option(
        "--jobs",
        "-j",
        min=1,
        envvar="XCRAFT_JOBS",
        show_default=False,
        help="How many packages build at once, those independent of each other: a third of the processors, rounded, "
        "and one by 4 GiB of memory at most, by default.",
    ),
]


Final = Annotated[
    bool, typer.Option("--final", help="Final builds, without development suffixes, like CI on the main branch.")
]


NoCheck = Annotated[
    bool,
    typer.Option(
        "--nocheck",
        help="Without running the tests of the specs, their %check, in the development builds, for faster development "
        "iterations: the final builds, like those of dependencies the remote storage misses, run them. The builds "
        "without --nocheck make those builds again, with their tests.",
    ),
]


def dev_ident(ctx: typer.Context, dev: str | None, *, final: bool, nocheck: bool = False) -> str | None:
    """Return the identifier of the development builds, or None for final builds: --final overrides $XCRAFT_DEV, and
    cannot be used with --nocheck.
    """
    if final and nocheck:
        msg = "--final and --nocheck cannot be used together: the final builds run the tests of the specs"
        raise typer.BadParameter(msg)
    if final:
        if (source := ctx.get_parameter_source("dev")) and source.name == "COMMANDLINE":  # not $XCRAFT_DEV
            msg = "--final and --dev cannot be used together"
            raise typer.BadParameter(msg)
        return None
    if not re.fullmatch(r"[a-zA-Z0-9]{1,16}", ident := dev or "dev"):
        msg = f"the development build ID must be 1 to 16 letters and digits: {ident}"
        raise typer.BadParameter(msg)
    return ident


BuiltAgainst = Annotated[
    list[str] | None,
    typer.Option(
        "--built-against",
        help="Upstream package, or package of ours, binary or source name: select the packages built against it whose "
        "only changes are its updates.",
        show_default=False,
    ),
]


def sign_builds(project: Project, key: str | None, *, final: bool, signer: Signer | None = None) -> None:
    """Make `signer`, or else `key`, or the default key, the key signing the builds of the command, see
    xcraft.signing.build_signer(): of the `final` builds, it must be configured.
    """
    try:
        project.signer = signer or build_signer(project, key, final=final)
        project.signer.public_key()  # in the keyring: before the builds, not after one
    except SigningError as e:
        raise typer.BadParameter(str(e)) from None


def choose_signer(project: Project, *, local: bool, dev_key: bool, key: str | None = None) -> Signer | None:
    """Return the key signing a snapshot: `key`, the developer's with `dev_key`, or the default one, see
    key_signer(), or none, for a `local` one only.
    """
    if key and dev_key:
        msg = "--key and --dev-key cannot be used together"
        raise typer.BadParameter(msg)
    signer = dev_signer(project) if dev_key else key_signer(project, key)
    if dev_key and not signer:
        msg = "no developer's key: run xcraft key create"
        raise typer.BadParameter(msg)
    if not (signer or local):
        msg = "no key to sign the packages: run xcraft key create, configure [sign], or use --key"
        raise typer.BadParameter(msg)
    return signer


def iso_signer(project: Project, key: str | None) -> Signer:
    """Return the key signing the ISO of the checkout: `key`, or the default one, see key_signer(), or else the
    developer's, made now.
    """
    return choose_signer(project, local=True, dev_key=False, key=key) or new_dev_key(project)
