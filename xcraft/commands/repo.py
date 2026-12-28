"""xcraft repo."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.text import Text

from xcraft import commands as cli
from xcraft.buildenv.graph import dependents
from xcraft.builds import devbuilds, scheduler
from xcraft.builds.cache import release_suffix
from xcraft.commands import package_argument, prepared_project, sign_builds
from xcraft.display import COMMAND, activity, console, warn
from xcraft.machines import vm
from xcraft.machines.hosts import REMOTE, Host, connected, copy_repo, install_packages, ssh_host
from xcraft.packages import is_debug
from xcraft.project import Project


def _hosts(hosts: list[str] | None) -> list[str] | None:
    for host in hosts or []:
        try:
            ssh_host(host)
        except ValueError as e:
            raise typer.BadParameter(str(e)) from None
    return hosts


def _vm_host(project: Project) -> Host:
    """Return the VM xcraft vm boot-iso started for the project, by its SSH port, without checking its host key, which
    each installation changes.
    """
    try:
        port = vm.ssh_port(project.state / "vm" / project.arch)
    except RuntimeError as e:
        raise typer.BadParameter(str(e), param_hint="--vm") from None
    return Host(f"the VM, on port {port}", vm.SSH_DESTINATION, vm.ssh_options(port))


def _check_built(project: Project, names: list[str], binaries: list[str]) -> None:
    """Raise when the packages `names` don't build all the `binaries` to install."""
    built = {b.name for n in names for b in project.packages[n].binaries if not is_debug(b.name)}
    if unknown := sorted(set(binaries) - built):
        msg = f"{', '.join(unknown)} not built by {', '.join(names)}, which only build {', '.join(sorted(built))}"
        raise typer.BadParameter(msg, param_hint="--install")


def _copy_to_host(host: Host, output: Path, ident: str, binaries: list[str], *, upgraded: list[str]) -> None:
    with activity(f"copying the repository to {host.name}"):
        remote = copy_repo(host, output, ident)
    console.print(f"[bold green]✓[/] Copied the repository to {host.name}: {remote}")
    if not (binaries or upgraded):
        return
    for kept, built in install_packages(host, output, ident, binaries, upgraded=upgraded):
        warn(f"{host.name}: {kept} is still installed instead of {built}.")


def repo(
    ctx: typer.Context,
    packages: Annotated[list[str] | None, package_argument("Package names. Omit to select all packages.")] = None,
    with_dependents: cli.Dependents = False,
    output: Annotated[
        Path | None,
        typer.Option(help="Write the repository here. Defaults to repo/ or repo-<NAME>/ for a test repository."),
    ] = None,
    baseurl: Annotated[
        str | None,
        typer.Option(
            help="Set the URL in the test .repo file. Defaults to the local repository directory. Incompatible "
            "with --host and --vm."
        ),
    ] = None,
    hosts: Annotated[
        list[str] | None,
        typer.Option(
            "--host",
            help=f"Copy the test repository to {REMOTE}/<NAME> on this SSH host. Use an SSH alias or "
            "ssh://\\[user@]host\\[:port]. Repeatable.",
            show_default=False,
            callback=_hosts,
        ),
    ] = None,
    to_vm: Annotated[
        bool,
        typer.Option(
            "--vm",
            help="Copy the test repository to the running xcraft VM as root over SSH.",
        ),
    ] = False,
    upgrade: Annotated[
        bool,
        typer.Option(
            "--upgrade",
            help="Upgrade the installed packages that the repository has, and replace those its packages obsolete. "
            "Requires --host or --vm.",
        ),
    ] = False,
    install: Annotated[
        list[str] | None,
        typer.Option(
            "--install",
            metavar="BINARY",
            help="Install or upgrade this binary package from the selected builds on the target. Requires --host "
            "or --vm. Repeatable.",
            show_default=False,
        ),
    ] = None,
    dev: cli.Dev = None,
    final: cli.Final = False,
    nocheck: cli.NoCheck = False,
    arch: cli.Arch = None,
    key: cli.Key = None,
    jobs: cli.Jobs = None,
) -> None:
    """Build an RPM repository with the packages and their dependencies, then check it.

    By default, build all packages. When named packages have development builds, the local test repository contains
    only those development builds and a .repo file. Use --dependents to include packages that build against them.
    Otherwise xcraft can list dependents to build before committing.

    To copy a test repository to a host or VM, name the packages and omit --final. Only with --host or --vm does
    xcraft use main branch builds for selected packages without development builds.
    """
    ident = cli.dev_ident(ctx, dev, final=final, nocheck=nocheck)
    if (hosts or to_vm or upgrade or install) and not (packages and ident):
        options = {"--host": hosts, "--vm": to_vm, "--upgrade": upgrade, "--install": install}
        selected = ", ".join(option for option, given in options.items() if given)
        msg = f"To deploy a test repository with {selected}, specify packages and omit --final."
        raise typer.BadParameter(msg)
    if (upgrade or install) and not (hosts or to_vm):
        msg = f"{'--upgrade' if upgrade else '--install'} requires --host or --vm."
        raise typer.BadParameter(msg)
    if (hosts or to_vm) and baseurl:
        msg = f"Test hosts use {REMOTE}/<NAME>. Omit --baseurl when using --host or --vm."
        raise typer.BadParameter(msg)
    project = prepared_project(packages, arch=arch)
    targets = [*map(ssh_host, hosts or []), *([_vm_host(project)] if to_vm else [])]  # before building
    names = list(packages or sorted(project.packages))
    if with_dependents:
        names += sorted(dependents(project.deps, names) - set(names))
    _check_built(project, names, install or [])
    sign_builds(project, key, final=ident is None)
    with project.exclusive():
        results, keys, autorev = scheduler.build(project, names, dev=ident, nocheck=nocheck, jobs=jobs)
        if failed := [r.name for r in results if r.failed]:
            msg = f"not built: {', '.join(failed)}"
            raise RuntimeError(msg)
        # the development builds of the given packages, alone, to install over a host's packages, and for the hosts,
        # the main branch's builds of the others, which it may have in other builds
        developed = sorted(set(names) & autorev.keys()) if packages else []
        if targets and (main := [n for n in names if n not in autorev]):
            warn(f"No development builds for {', '.join(main)}. Using the main branch builds for those packages.")
            developed = sorted(names)
        output = (output or project.root / (f"repo-{ident}" if developed else "repo")).absolute()
        devbuilds.make_repo(project, developed or [r.name for r in results], output, keys, alone=bool(developed))
    console.print(Text.assemble(("✓ ", "bold green"), f"All dependencies are satisfied. Repository ready at {output}"))
    if developed and ident:
        url = baseurl or (f"file://{REMOTE}/{ident}" if targets else f"file://{output}")
        repo_file = output / f"xcraft-{ident}.repo"
        gpgkey = " ".join(f"{url.rstrip('/')}/{file}" for file in devbuilds.sign_repo(project, output, developed, keys))
        # the highest priority dnf documents, which the hosts' own repositories may have, like XCP-ng's: dnf
        # ignores the packages of a repository of a lower priority, the default one, that a higher one has
        repo_file.write_text(
            f"[xcraft-{ident}]\nname=xcraft development builds {ident}\nbaseurl={url}\n"
            f"enabled=1\npriority=1\ngpgcheck=1\nrepo_gpgcheck=1\ngpgkey={gpgkey}\nmetadata_expire=0\n"
        )
        # by their names in the specs, which those with %autorev in theirs don't have once built
        binaries = {
            b.name: n
            for name in developed
            for b, n in zip(
                project.packages[name].binaries,
                project.packages[name].built_names(release_suffix(keys[name])),
                strict=True,
            )
            if not is_debug(n)
        }
        for host in targets:
            with connected(host) as shared:
                _copy_to_host(
                    shared,
                    output,
                    ident,
                    [binaries[b] for b in install or []],
                    upgraded=list(binaries.values()) if upgrade else [],
                )
        if not targets:
            console.print(f"on the hosts, with this directory at {url}:", markup=False)
            console.print(
                Text.assemble(
                    f"  copy {repo_file.name} to /etc/yum.repos.d/, then: ",
                    (f"dnf upgrade --refresh {' '.join(binaries.values())}", COMMAND),
                )
            )
    scheduler.hint_unbuilt_dependents(project, names, ident)  # none without packages, or with --dependents
