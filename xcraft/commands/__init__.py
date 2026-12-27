"""The xcraft subcommands, one per module, and what they share."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from pydantic import TypeAdapter, ValidationError
from typer.core import TyperGroup, TyperOption
from typer.models import ArgumentInfo

from xcraft import branches
from xcraft.buildenv import resolution
from xcraft.buildenv.lock import cached_lock
from xcraft.packaging import links
from xcraft.packaging.patchset import guess_package, repo_name
from xcraft.project import Project, Publish, Remote, StorageName
from xcraft.signing import Signer, SigningError, build_signer
from xcraft.storage import remote


def complete_package(incomplete: str) -> list[str]:
    """Return the packages starting with `incomplete`, for the shell completion."""
    try:
        # without waiting for xcraft clean, which leaves the packages and the lock
        return sorted(name for name in Project.find(use=False).package_dirs if name.startswith(incomplete))
    except (RuntimeError, OSError, ValueError):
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


def package_argument(help: str) -> ArgumentInfo:  # noqa: A002, like typer's
    """Return the argument of the package, or packages, of a command, which `help` tells what it does with."""
    return ArgumentInfo(default=..., help=help, show_default=False, autocompletion=complete_package)


def subcommand_defaults(ctx: typer.Context) -> None:
    """Make the options given before the subcommand of `ctx` its defaults: those given after it win. Raise when one
    given on the command line is not for it.
    """
    if not (name := ctx.invoked_subcommand) or not isinstance(ctx.command, TyperGroup):
        return
    known = {p.name for p in ctx.command.commands[name].params}
    for option in ctx.command.params:
        source = ctx.get_parameter_source(option.name or "")
        if not source or source.name != "COMMANDLINE":  # like $XCRAFT_KEY
            continue
        if option.name not in known:
            msg = f"not supported by {ctx.command_path} {name}"
            raise typer.BadParameter(msg, param_hint=option.opts[0])
        os.environ.pop(str(option.envvar), None)  # which would win over the defaults
    ctx.default_map = {name: {k: v for k, v in ctx.params.items() if v is not None}}


Packages = Annotated[list[str] | None, package_argument("Packages, all by default.")]
Dependents = Annotated[bool, typer.Option("--dependents", help="Also build the packages built against these ones.")]
Verbose = Annotated[bool, typer.Option("--verbose", "-v", help="Show the build logs.")]


Key = Annotated[
    str | None,
    typer.Option(
        "--key",
        metavar="FINGERPRINT",
        envvar="XCRAFT_KEY",
        help="GPG key to sign with, instead of \\[sign] in xcraft.toml, or else the developer's key.",
    ),
]


Buffers = Annotated[
    bool,
    typer.Option(
        "--buffers",
        hidden=True,
        help="Read the specs as an editor has them, a JSON object of their texts by path, on stdin, and write the "
        "files changed in the same form on stdout, rather than to the disk: for xcraft lsp. The messages go to stderr.",
    ),
]


_BUFFERS = TypeAdapter(dict[str, str])


def read_buffers() -> dict[Path, str]:
    """Return the texts of the specs an editor has, by resolved path, from stdin, see Buffers."""
    return {Path(p).resolve(): text for p, text in _BUFFERS.validate_json(sys.stdin.buffer.read()).items()}


def write_buffers(files: dict[Path, str]) -> None:
    """Write the texts of the `files` changed for an editor to stdout, see Buffers."""
    sys.stdout.buffer.write(_BUFFERS.dump_json({str(path): text for path, text in files.items()}))
    sys.stdout.flush()


To = Annotated[StorageName, typer.Option("--to", help="Remote storage, by its name in xcraft.toml, \\[remote.<name>].")]


def complete_arch(incomplete: str) -> list[str]:
    """Return the architectures of the project starting with `incomplete`, for the shell completion."""
    try:
        return [p.arch for p in Project.find(use=False).all_platforms() if p.arch.startswith(incomplete)]
    except (RuntimeError, OSError, ValueError):
        return []


Arch = Annotated[
    str | None,
    typer.Option(
        help="RPM architecture to work on, like aarch64. $XCRAFT_ARCH, or the host's, by default.",
        show_default=False,
        autocompletion=complete_arch,
    ),
]


def package_of_repo(project: Project, repo: Path, package: str | None) -> str:
    """Return the package of the git tree `repo`: `package`, or the one named after its repository."""
    name = repo_name(repo)
    # the specs parsed only when the name of the repository is not the one of a package directory
    if not (package := package or (name if name in project.package_dirs else guess_package(name, project.parsed))):
        msg = f"no package matches the repository {name}, give it with --package"
        raise typer.BadParameter(msg)
    if package not in project.package_dirs:
        msg = f"unknown package: {package}"
        raise typer.BadParameter(msg)
    return package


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
    branches.configure_merge_driver(project)
    project.frozen, project.readonly = locked, readonly
    resolution.prepare(project)
    if not excluded and (others := sorted(set(names or []) - project.packages.keys())):
        msg = f"the RPM specs exclude {project.arch} for these packages: {', '.join(others)}"
        raise typer.BadParameter(msg)
    return project


def remote_storage(project: Project, to: StorageName = "main", *, write: bool = True, remove: bool = False) -> Remote:
    """Return the remote storage of the project, which the command needs, to `write` to it, or only `remove` from it,
    see remote.named_storage().
    """
    try:
        return remote.named_storage(project, to, write=write, remove=remove)
    except remote.RemoteError as e:
        raise typer.BadParameter(str(e)) from e


VERSIONS = "Build versions"
"""The panel of the options telling the versions of the builds, in the help of the commands."""


def staged(project: Project, stage: str) -> Project:
    """Return `project` publishing to its `stage`. Raise when `stage` is not the name of a stage."""
    try:
        publish = Publish.model_validate(project.config.publish.model_dump() | {"stage": stage})
    except ValidationError as e:
        msg = "stage must start with a letter, digit or underscore and contain only letters, digits, _, - or ."
        raise typer.BadParameter(msg, param_hint="--stage") from e
    return replace(project, config=project.config.model_copy(update={"publish": publish}))


Dev = Annotated[
    str | None,
    typer.Option(
        "--dev",
        metavar="NAME",
        rich_help_panel=VERSIONS,
        envvar="XCRAFT_DEV",
        help="Name in the suffix of the development builds, <release>+b<n>~<counter>.NAME, which the packages whose "
        "build ID differs from the main branch's get. dev by default.",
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
        help="Packages built at once, among those independent of each other: by default, a third of the processors, "
        "and at most one per 4 GiB of memory.",
    ),
]


Final = Annotated[
    bool,
    typer.Option(
        "--final",
        rich_help_panel=VERSIONS,
        help="Final builds, without development suffix, as CI makes them on the main branch, even for the changed "
        "packages.",
    ),
]


Locked = Annotated[bool, typer.Option("--locked", help="Fail rather than change the locks, for CI.")]


Local = Annotated[
    bool, typer.Option("--local", help="On this machine, rather than on the builder of the architecture, if any.")
]


NoCheck = Annotated[
    bool,
    typer.Option(
        "--nocheck",
        help="Skip the %check tests in the development builds, for faster iterations. Final builds always run them, "
        "and the next build without --nocheck builds the packages again.",
    ),
]


def check_dev_ident(ident: str, param_hint: str | None = None) -> None:
    """Raise when `ident` is not an identifier of development builds: 1 to 16 letters and digits."""
    if not re.fullmatch(r"[a-zA-Z0-9]{1,16}", ident):
        msg = f"a development build name is 1 to 16 letters or digits: {ident!r}"
        raise typer.BadParameter(msg, param_hint=param_hint)


def dev_ident(ctx: typer.Context, dev: str | None, *, final: bool, nocheck: bool = False) -> str | None:
    """Return the identifier of the development builds, or None for final builds: --final overrides $XCRAFT_DEV, and
    cannot be used with --nocheck.
    """
    if final and nocheck:
        msg = "final builds run the %check of the specs. Remove --nocheck."
        raise typer.BadParameter(msg)
    if final:
        if (source := ctx.get_parameter_source("dev")) and source.name == "COMMANDLINE":  # not $XCRAFT_DEV
            msg = "--final and --dev cannot be used together"
            raise typer.BadParameter(msg)
        return None
    check_dev_ident(ident := dev or "dev")
    return ident


def forwarded(ctx: typer.Context) -> list[str]:
    """Return the options of the command line for the same command on a builder, but those of the identity of the builds
    and the architecture, which its callers give, and of this machine.
    """
    args = []
    for option in ctx.command.get_params(ctx):
        value = ctx.params.get(option.name or "")
        if isinstance(option, TyperOption) and value and option.name not in {"dev", "final", "key", "arch", "local"}:
            args.append(option.opts[0] if value is True else f"{option.opts[0]}={value}")
    return args


def builder_ident(ident: str | None, key: str | None) -> str:
    """Require development builds signed with the developer key on a builder."""
    if ident is None or key:
        msg = "remote builders sign with the developer key only. Add --local to use --final or --key."
        raise typer.BadParameter(msg)
    return ident


def sign_builds(project: Project, key: str | None, *, final: bool, signer: Signer | None = None) -> None:
    """Make `signer`, or else `key`, or the default key, the key signing the builds of the command, see
    xcraft.signing.build_signer(): of the `final` builds, it must be configured. Its errors are of the options.
    """
    try:
        project.signer = signer or build_signer(project, key, final=final)
        project.signer.public_key()  # checks that the keyring has it before the builds, rather than after one
    except SigningError as e:
        raise typer.BadParameter(str(e)) from None
