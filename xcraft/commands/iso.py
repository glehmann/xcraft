"""xcraft iso."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from xcraft import commands as cli
from xcraft.builds import scheduler
from xcraft.commands import package_argument
from xcraft.display import console
from xcraft.distribution.iso import (
    IsoRequest,
    builder_iso_keys,
    checkout_iso,
    checkout_netinstall,
    existing_checkout_iso,
)
from xcraft.machines import builders
from xcraft.project import Project
from xcraft.signing import build_signer


def _request(
    project: Project,
    ident: str | None,
    key: str | None,
    *,
    netinstall: bool,
    volid: str | None,
    nocheck: bool,
    only: list[str] | None,
) -> IsoRequest:
    """Return the request of the ISO of the checkout, see made_iso(), checking the packages `only`, and signing the
    builds as it needs.
    """
    if unknown := sorted(set(only or []) - project.package_dirs.keys()):
        msg = f"unknown package(s): {', '.join(unknown)}"
        raise typer.BadParameter(msg)
    signer = build_signer(project, key, final=False)
    cli.sign_builds(project, key, final=ident is None, signer=signer)
    return IsoRequest(
        netinstall=netinstall,
        volid=volid,
        signer=signer,
        dev=ident,
        nocheck=nocheck,
        published=not key,  # CI's, without key
        only=None if only is None else tuple(only),
    )


def made_iso(
    project: Project,
    ident: str | None,
    key: str | None,
    output: Path | None = None,
    *,
    local: bool,
    netinstall: bool = False,
    volid: str | None = None,
    nocheck: bool = False,
    only: list[str] | None = None,
) -> Path:
    """Return the ISO of the checkout, see checkout_iso(), made on the builder of the architecture of `project`, if
    any, unless `local`, with the development builds `ident`: natively, as the programs of its packages run to make
    it, emulated here otherwise, and copied back, see builders.iso(), unless cached or in the remote storage, see
    existing_checkout_iso(); of the developer's key, like its builds. A partial one with `only`, of those packages
    built only, with a hint at building the packages built against these, see scheduler.hint_unbuilt_dependents().
    """
    request = _request(project, ident, key, netinstall=netinstall, volid=volid, nocheck=nocheck, only=only)
    found = None
    if not local and (host := builders.builders().get(project.arch)):
        ident = cli.builder_ident(ident, key)
        flags = [*(["--netinstall"] if netinstall else []), *(["--volume-id", volid] if volid else [])]
        flags += [*(["--nocheck"] if nocheck else []), *(["--locked"] if project.frozen else [])]
        args = [*(only or []), *flags, "--dev", ident, "--arch", project.arch, "--local"]

        def made() -> list[str]:
            return builder_iso_keys(project, request)

        if not (found := existing_checkout_iso(project, request, output)):
            with project.exclusive():
                if code := builders.iso(project, host, args, made, ident):
                    raise typer.Exit(code)
    path = found or checkout_iso(project, request, output)
    scheduler.hint_unbuilt_dependents(project, only or [], ident)
    return path


def made_netinstall(
    project: Project, ident: str | None, key: str | None, *, nocheck: bool = False, only: list[str] | None = None
) -> tuple[Path, Path]:
    """Return the netinstall ISO of the checkout and its network repository, see checkout_netinstall(): made here, as
    the repository is the local snapshot it is made of. Otherwise like made_iso().
    """
    request = _request(project, ident, key, netinstall=True, volid=None, nocheck=nocheck, only=only)
    found = checkout_netinstall(project, request)
    scheduler.hint_unbuilt_dependents(project, only or [], ident)
    return found


def iso(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Packages to build, for a partial ISO of them.")] = None,
    netinstall: Annotated[
        bool,
        typer.Option(
            "--netinstall",
            help="Make a netinstall ISO, without the packages, which the installer downloads from a repository.",
        ),
    ] = False,
    output: Annotated[
        Path | None,
        typer.Option(help="Path of the ISO. .xcraft/iso/<name>-<version>-<id>-<arch>\\[-netinstall].iso by default."),
    ] = None,
    volid: Annotated[
        str | None, typer.Option("--volume-id", "-V", help="Volume id. \\[iso] volid of xcraft.toml by default.")
    ] = None,
    locked: cli.Locked = False,
    arch: cli.Arch = None,
    key: cli.Key = None,
    dev: cli.Dev = None,
    final: cli.Final = False,
    nocheck: cli.NoCheck = False,
    local: cli.Local = False,
    _maintenance: cli.Maintenance = None,
) -> None:
    r"""Make the installation ISO from a local snapshot, the one xcraft publish --local makes.

    The installer's root filesystem, install.img, comes from the snapshot, which has its packages, and so does the
    repository of the ISO, with \[iso] packages and what they need. The hook of the project, iso/hook, makes what is
    particular to the distribution. Like xcraft build, it has the development builds of the packages whose build ID is
    not the main branch's, unless --final.

    With packages, a partial ISO, to iterate quickly: only these packages are built, and the others are their latest
    builds, whatever they are built against, rather than built again; with a name of its own, ending in -partial. A
    hint names the packages built against them to build before committing.

    It is made on the builder of the architecture, if any, unless --local, which --final and --key need then: natively,
    rather than with the programs of its packages emulated here, then copied back.
    """
    ident = cli.dev_ident(ctx, dev, final=final, nocheck=nocheck)
    project = Project.find(arch)
    project.frozen = locked
    path = made_iso(
        project, ident, key, output, local=local, netinstall=netinstall, volid=volid, nocheck=nocheck, only=packages
    )
    console.print(f"[bold green]✓[/] {path}")
