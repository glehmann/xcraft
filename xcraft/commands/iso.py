"""xcraft iso."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from xcraft.commands import (
    Arch,
    Dev,
    Final,
    Key,
    Locked,
    Maintenance,
    NoCheck,
    dev_ident,
    package_argument,
    sign_builds,
)
from xcraft.display import console
from xcraft.distribution.iso import checkout_iso, checkout_iso_key
from xcraft.machines import builders
from xcraft.project import Project
from xcraft.signing import iso_signer

Local = Annotated[
    bool,
    typer.Option("--local", help="Make it on this machine, rather than on the builder of the architecture, if any."),
]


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
    it, emulated here otherwise, and copied back, see builders.iso(); of the developer's key, like its builds. A
    partial one with `only`, of those packages built only.
    """
    if unknown := sorted(set(only or []) - project.package_dirs.keys()):
        msg = f"unknown package(s): {', '.join(unknown)}"
        raise typer.BadParameter(msg)
    signer = iso_signer(project, key)
    sign_builds(project, key, final=ident is None, signer=signer)
    if not local and (host := builders.builders().get(project.arch)):
        if ident is None or key:
            msg = "a builder makes the ISO of the developer's key: --final and --key make it here, with --local"
            raise typer.BadParameter(msg)
        flags = [*(["--netinstall"] if netinstall else []), *(["-V", volid] if volid else [])]
        flags += [*(["--nocheck"] if nocheck else []), *(["--locked"] if project.frozen else [])]
        args = [*(only or []), *flags, "--dev", ident, "--arch", project.arch, "--local"]

        def made() -> str:
            return checkout_iso_key(
                project, netinstall=netinstall, volid=volid, signer=signer, dev=ident, nocheck=nocheck, only=only
            )

        with project.exclusive():
            if code := builders.iso(project, host, args, made, ident):
                raise typer.Exit(code)
    return checkout_iso(
        project,
        output,
        netinstall=netinstall,
        volid=volid,
        signer=signer,
        dev=ident,
        nocheck=nocheck,
        published=not key,  # CI's, rather than one made with the developer's key
        only=only,
    )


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
    volid: Annotated[str | None, typer.Option("-V", help="Volume id. \\[iso] volid of xcraft.toml by default.")] = None,
    locked: Locked = False,
    arch: Arch = None,
    key: Key = None,
    dev: Dev = None,
    final: Final = False,
    nocheck: NoCheck = False,
    local: Local = False,
    _maintenance: Maintenance = None,
) -> None:
    r"""Make the installation ISO from a local snapshot, the one xcraft publish --local makes.

    The installer's root filesystem, install.img, comes from the snapshot, which has its packages, and so does the
    repository of the ISO, with \[iso] packages and what they need. The hook of the project, iso/hook, makes what is
    particular to the distribution. Like xcraft build, it has the development builds of the packages whose build ID is
    not the main branch's, unless --final.

    With packages, a partial ISO, to iterate quickly: only these packages are built, and the others are their latest
    builds, whatever they are built against, rather than built again; with a name of its own, ending in -partial.

    It is made on the builder of the architecture, if any, unless --local: natively, rather than with the programs of
    its packages emulated here, then copied back.
    """
    ident = dev_ident(ctx, dev, final=final, nocheck=nocheck)
    project = Project.find(arch)
    project.frozen = locked
    path = made_iso(
        project, ident, key, output, local=local, netinstall=netinstall, volid=volid, nocheck=nocheck, only=packages
    )
    console.print(f"[bold green]✓[/] {path}")
