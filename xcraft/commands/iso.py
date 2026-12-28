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
    """Return the request of the ISO of the checkout, see made_iso(), and make its key the one signing
    the builds.
    """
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
    """Return the ISO of the checkout, see checkout_iso(), with the development builds `ident`.

    The builder of the architecture makes it, if any, unless `local`: the programs of its packages run natively there,
    and emulated here. It is then copied back, see builders.iso(). An ISO that is cached or stored is taken instead, see
    existing_checkout_iso(). With `only`, it is a partial ISO: only those packages are built, and a hint names the
    packages built against them, see scheduler.hint_unbuilt_dependents().
    """
    request = _request(project, ident, key, netinstall=netinstall, volid=volid, nocheck=nocheck, only=only)
    if local or not (host := builders.builders().get(project.arch)):
        path = checkout_iso(project, request, output)
    else:
        ident = cli.builder_ident(ident, key)
        if not (path := existing_checkout_iso(project, request, output)):
            flags = [*(["--netinstall"] if netinstall else []), *(["--volume-id", volid] if volid else [])]
            flags += [*(["--nocheck"] if nocheck else []), *(["--locked"] if project.frozen else [])]
            args = [*(only or []), *flags, "--dev", ident, "--arch", project.arch, "--local"]
            with project.exclusive():
                if code := builders.iso(project, host, args, lambda: builder_iso_keys(project, request), ident):
                    raise typer.Exit(code)
            return checkout_iso(project, request, output)  # the builder gave the hint already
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
    packages: Annotated[
        list[str] | None, package_argument("Build only these packages for a partial ISO. Omit for a complete ISO.")
    ] = None,
    netinstall: Annotated[
        bool,
        typer.Option(
            "--netinstall",
            help="Create a smaller ISO that downloads packages during installation.",
        ),
    ] = False,
    output: Annotated[
        Path | None,
        typer.Option(
            help="Write the ISO here. Full snapshots default to "
            ".xcraft/iso/<name>-<version>-<id>-<arch>\\[-netinstall].iso."
        ),
    ] = None,
    volid: Annotated[
        str | None,
        typer.Option("--volume-id", "-V", help="Set the volume ID. Defaults to volid in \\[iso] in xcraft.toml."),
    ] = None,
    locked: cli.Locked = False,
    arch: cli.Arch = None,
    key: cli.Key = None,
    dev: cli.Dev = None,
    final: cli.Final = False,
    nocheck: cli.NoCheck = False,
    local: cli.Local = False,
) -> None:
    r"""Create an installation ISO from the current checkout.

    xcraft prepares a local snapshot, builds install.img and includes the packages in \[iso] and their
    dependencies. The project's iso/hook customizes the image.

    Naming packages creates a partial ISO for testing. xcraft builds only those packages and uses the latest
    available builds for the rest, even if their dependencies have changed. It can list dependents to build before
    committing. The default filename ends in -partial.iso.

    As with xcraft build, changed packages get development builds by default. If a builder is configured, xcraft
    creates the ISO there and copies it back unless you use --local. Add --local to use --final or --key in that
    case.
    """
    ident = cli.dev_ident(ctx, dev, final=final, nocheck=nocheck)
    project = cli.unprepared_project(packages, arch=arch)
    project.frozen = locked
    path = made_iso(
        project, ident, key, output, local=local, netinstall=netinstall, volid=volid, nocheck=nocheck, only=packages
    )
    console.print(f"[bold green]✓[/] {path}")
