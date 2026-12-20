"""xcraft reuse."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

import typer
from rpm_version import evr_compare

from xcraft import branches
from xcraft.buildenv.resolution import upstream_sources
from xcraft.builds import buildid, scheduler
from xcraft.builds.buildid import BuildIdError
from xcraft.commands import BuiltAgainst, package_argument, prepared_project
from xcraft.display import console, hint, warn
from xcraft.distribution import publish as publisher
from xcraft.packaging import links
from xcraft.storage import remote

if TYPE_CHECKING:
    from xcraft.buildenv.buildlock import BuildId
    from xcraft.project import Project


def _ours(project: Project, names: list[str]) -> dict[str, str]:
    """Return those of `names` that are packages of ours, by package or binary name, with their packages."""
    binaries = {b.name: name for name, package in project.packages.items() for b in package.binaries}
    return {n: n if n in project.packages else binaries[n] for n in names if n in project.packages or n in binaries}


def _show_refused(refused: dict[str, str], branch: str | None) -> None:
    """Warn of the packages not reused, with why, `refused`, and hint how to reuse their builds of `branch` anyway."""
    for name, reason in sorted(refused.items()):
        warn(f"{name}: not reusing its build of {branch}: {reason}")
    if refused:
        hint(
            "when these changes don't need a rebuild either, ",
            f"xcraft reuse {' '.join(sorted(refused))}",
            " keeps their builds anyway",
        )


def _unsigned(project: Project, ids: dict[str, BuildId], names: list[str]) -> dict[str, list[str]]:
    """Return the architectures whose builds of `names`, of the build IDs `ids`, the main remote storage hasn't whole,
    signed by a key it trusts, by name: on those their specs build them for, whatever the local caches have.
    """
    if not names:  # without the remote storage
        return {}
    main, missing = remote.named_storage(project, "main", write=False), dict[str, list[str]]()
    for platform in project.all_platforms():
        for name in names:
            if (
                name in platform.parsed
                and not platform.parsed[name].excluded
                and not publisher.main_signer(platform, main, name, f"{ids[name].key}+b{ids[name].build}")
            ):
                missing.setdefault(name, []).append(platform.arch)
    return missing


def _check_restored(project: Project, ids: dict[str, BuildId], names: list[str]) -> None:
    """Check that the main remote storage has the builds of `names` the build IDs `ids` restore, see _unsigned()."""
    if missing := _unsigned(project, ids, names):
        builds = ", ".join(f"{n} +b{ids[n].build} for {', '.join(a)}" for n, a in sorted(missing.items()))
        msg = (
            f"the main remote storage has no build signed by a key it trusts of {builds}, which the build IDs restore, "
            "and a restored build is never rebuilt: put it back in the storage, or change the package, like its "
            "release, for a new build"
        )
        raise BuildIdError(msg)


def _show_restored(project: Project, fork: buildid.Base, before: dict[str, BuildId], ids: dict[str, BuildId]) -> None:
    """Show the build IDs `ids` replacing those `before`, and warn of those going lower than the main branch's."""
    lower = []
    for name in sorted(n for n, i in ids.items() if i != before.get(n)):
        i, was, main = ids[name], before.get(name), fork.ids.get(name)
        restored = f", restored from {i.restored_from[:12]}" if i.restored_from else ""
        console.print(f"{name}: {f'+b{was.build} of {was.evr}' if was else 'none'} → +b{i.build} of {i.evr}{restored}")
        if main and main.evr and i.evr and evr_compare(f"{i.evr}+b{i.build}", f"{main.evr}+b{main.build}") < 0:
            lower.append(name)
    if lower:
        warn(
            f"{', '.join(lower)} go back to lower builds than those of {project.config.main_branch}: say so in the "
            "pull request, as the hosts testing it upgrade them with dnf distro-sync only"
        )


def _restore(names: list[str], revision: str) -> None:
    """Restore the builds of the commit of `revision`, on the first-parent line of the main branch: of `names`, those of
    their keys or accepting them, or of all the packages, those of their keys, which the main remote storage has, signed
    by a key it trusts, on all their architectures.
    """
    project = prepared_project(names)
    links.check_none(project, "restoring builds")
    with project.exclusive():
        fork = buildid.base(project)
        if not fork or fork.maintenance or fork.preview or not fork.point:
            msg = f"restoring builds is for the branches of {project.config.main_branch}, in a git repository"
            raise typer.BadParameter(msg)
        if not (commit := branches.revision_commit(project, revision)):
            msg = f"{revision} isn't a revision of the checkout: fetch it"
            raise typer.BadParameter(msg)
        if not branches.on_first_parent(project, commit, fork.point):
            msg = (
                f"{commit[:12]} isn't a commit of the first-parent line of {project.config.main_branch} as fetched: "
                "fetch it, with git fetch --unshallow in a shallow clone"
            )
            raise typer.BadParameter(msg)
        before, lacking = buildid.read(project), dict[str, list[str]]()

        def available(name: str, i: BuildId) -> bool:
            lacking[name] = _unsigned(project, {name: i}, [name]).get(name, [])
            return not lacking[name]

        # the dependencies first: the packages built against a build the storage lacks aren't restored either
        restores = buildid.Restores(project, commit, names or None, available)
        ids = buildid.compute(project, fork, restores=restores)
        for name in sorted(restores.unavailable):
            arches = ", ".join(lacking[name])
            warn(f"{name}: the main remote storage has no build of {commit[:12]} signed by a trusted key on {arches}")
        # those restored already, accepted ones too
        _check_restored(project, ids, sorted(n for n, i in ids.items() if i.restored_from and n not in lacking))
        restored = sorted(n for n, i in ids.items() if i.restored_from == commit)
        for name, why in sorted(restores.refused.items()):
            warn(f"{name}: not restoring a build: {why}")
        if accepting := sorted(restores.accepting - set(names)):
            hint(
                f"the builds of {commit[:12]} of {', '.join(accepting)} accept their keys, without being made from "
                "them: when the changes since don't need a rebuild, ",
                f"xcraft reuse --from {commit[:12]} {' '.join(accepting)}",
                " restores them",
            )
        buildid.update(project, ids=ids)
        _show_restored(project, fork, before, ids)
        if not restored:
            console.print(f"no build of {commit[:12]} restored")


def _check() -> None:
    """Check the build IDs as --locked does, and that the main remote storage has the builds they restore."""
    project = prepared_project(locked=True)
    with project.exclusive():
        buildid.update(project)
        ids = buildid.read(project)
        restored = sorted(n for n, i in ids.items() if i.restored_from)
        _check_restored(project, ids, restored)
    console.print(f"the main remote storage has the restored builds: {', '.join(restored) or 'none'}")


def _keep(packages: list[str], built_against: list[str]) -> None:
    """Keep the builds of the main branch of `packages`, and of those whose only changes are updates of `built_against`,
    see reuse().
    """
    project = prepared_project(packages)
    with project.exclusive():
        ours = _ours(project, built_against)
        # first, as it may lock them
        upstream = [d for d in built_against if d not in ours]
        sources = upstream_sources(project, upstream) if upstream else []
        refused: dict[str, str] = {}
        changed = buildid.reuse(project, packages, sources, sorted({*ours.values()}), refused)
        ids, branch = buildid.read(project), branches.fork_branch(project)
        forked = base.ids if (base := buildid.base(project)) else {}
        reused = sorted(n for n in {*changed, *packages} if (i := ids.get(n)) and i.accepts)
        missing = scheduler.missing_builds(project, reused) if reused else {}
        for name in sorted({*changed, *packages}):
            if not (i := ids.get(name)):
                continue
            if i.accepts and (arches := missing.get(name)):
                warn(
                    f"{name}: build +b{i.build} of {branch} is neither cached nor in the remote "
                    f"storage for {', '.join(arches)}. A reused build is never rebuilt, so building there fails; bump "
                    "the release instead."
                )
            elif i.accepts:
                console.print(f"[bold]{name}[/]: reusing build +b{i.build} from {branch}")
            elif i.same(forked.get(name)):
                console.print(f"{name}: already uses build +b{i.build} from {branch}")
            elif name in packages and name not in forked:
                warn(f"{name}: new package, no build to reuse from {branch}")
            elif name in packages:
                warn(
                    f"{name}: the package files changed, so the build of {branch} can't be reused. The build number "
                    f"stays +b{i.build}; the build key reflects the current dependencies."
                )
            elif name not in refused:
                console.print(f"{name}: build +b{i.build}")
        _show_refused(refused, branch)


def reuse(
    packages: Annotated[
        list[str] | None,
        package_argument("Packages to keep the builds of the main branch of, or to restore the builds of --from."),
    ] = None,
    built_against: BuiltAgainst = None,
    revision: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Restore older builds of the main branch: those of this commit of its first-parent line, of the "
            "packages given, or of all of them, of their keys.",
            show_default=False,
        ),
    ] = None,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Check the build IDs as --locked does, and that the main remote storage has the builds they restore, "
            "signed, on all their architectures: for CI, before merging.",
        ),
    ] = False,
) -> None:
    """Keep the builds of the main branch for packages whose changes don't need a rebuild, like an ABI-compatible update
    of what they are built against.

    Those of the given packages, whatever changed but their own directories, and of those whose only changes are updates
    of the --built-against packages: upstream ones, like an ABI compatible security fix, or ours they are built against,
    like a fix of xen leaving its interfaces as they are. Their build IDs accept the changes, until they change again.
    The packages built against them keep their builds too, unless they changed otherwise. Say why in the commit.

    With --from, restore older builds of the main branch instead, after a revert: those of a commit of its first-parent
    line, of their keys, or accepting them for the packages given. With --check, check the build IDs, and that the main
    remote storage has the builds they restore, for CI.
    """
    if check or revision:
        if built_against or (check and (packages or revision)):
            msg = "--check and --from go without --built-against, and --check without packages"
            raise typer.BadParameter(msg)
        _check() if check else _restore(packages or [], revision or "")
        return
    if not (packages or built_against):
        msg = "specify a package or use --built-against, or --from"
        raise typer.BadParameter(msg)
    _keep(packages or [], built_against or [])
