"""xcraft reuse."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

import typer
from rpm_version import evr_compare

from xcraft import branches
from xcraft.buildenv.resolution import upstream_sources
from xcraft.builds import buildid, scheduler
from xcraft.builds.buildid import BuildIdError
from xcraft.commands import package_argument, prepared_project
from xcraft.display import console, hint, warn
from xcraft.distribution import publish as publisher
from xcraft.packaging import links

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
        warn(f"{name}: skipping reuse of the build from {branch}: {reason}")
    if refused:
        hint(
            "when these changes don't need a rebuild either, ",
            f"xcraft reuse {' '.join(sorted(refused))}",
            " keeps their builds anyway",
        )


def _check_restored(platforms: list[Project], ids: dict[str, BuildId]) -> None:
    """Check that the main remote storage has the builds the build IDs `ids` restore, see unsigned_builds()."""
    if missing := publisher.unsigned_builds(platforms, ids):
        msg = (
            f"The main remote lacks trusted, signed copies of these restored builds: {', '.join(missing)}. "
            "xcraft never rebuilds a restored build. Put the original back or change the package, for example "
            "by bumping its release."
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
            f"These builds are lower than those on {project.config.main_branch}: {', '.join(lower)}. Mention "
            "this in the pull request. Test hosts need dnf distro-sync to switch to them."
        )


def _restore(names: list[str], revision: str) -> None:
    """Restore the builds of the commit of `revision`, on the first-parent line of the main branch, made from the
    current keys of `names`, or of all the packages, which the main remote storage has, signed by a key it trusts, on
    all their architectures.
    """
    project = prepared_project(names)
    links.check_none(project, "restoring builds")
    with project.exclusive():
        fork = buildid.base(project)
        if not fork or fork.maintenance or fork.preview:
            msg = f"Restoring builds requires a Git branch based on {project.config.main_branch}."
            raise typer.BadParameter(msg)
        if not (commit := branches.revision_commit(project, revision)):
            msg = f"Revision {revision} is missing from this checkout. Retrieve it with git fetch"
            raise typer.BadParameter(msg)
        if not branches.on_first_parent(project, commit, fork.point):
            msg = (
                f"Commit {commit[:12]} is outside the available first-parent history of "
                f"{project.config.main_branch}. Retrieve missing history with git fetch. For a shallow clone, "
                "use git fetch --unshallow"
            )
            raise typer.BadParameter(msg)
        before, platforms = buildid.read(project), project.all_platforms()
        checked: dict[str, BuildId] = {}

        def available(name: str, i: BuildId) -> bool:
            if missing := publisher.unsigned_builds(platforms, {name: i}):
                warn(f"{name}: the main remote lacks trusted, signed builds for {commit[:12]}: {', '.join(missing)}")
                return False
            checked[name] = i
            return True

        # the dependencies first: the packages built against a build the storage lacks aren't restored either
        restores = buildid.Restores(project, commit, names, available)
        ids = buildid.compute(project, fork, restores=restores)
        # the other builds restored already, accepted ones too
        _check_restored(platforms, {n: i for n, i in ids.items() if i.restored_from and i != checked.get(n)})
        restored = sorted(n for n, i in ids.items() if i.restored_from == commit)
        for name, why in sorted(restores.refused.items()):
            warn(f"{name}: skipping restoration: {why}")
        buildid.update(project, ids=ids)
        _show_restored(project, fork, before, ids)
        if not restored:
            console.print(f"No builds restored from {commit[:12]}.")


def _check() -> None:
    """Check the build IDs as --locked does, and that the main remote storage has the builds they restore."""
    project = prepared_project(locked=True)
    with project.exclusive():
        buildid.update(project)
        restored = {n: i for n, i in sorted(buildid.read(project).items()) if i.restored_from}
        _check_restored(project.all_platforms(), restored)
    console.print(f"Restored builds available on the main remote: {', '.join(restored) or 'none'}")


def _keep(packages: list[str], built_against: list[str]) -> None:
    """Keep the builds of the main branch of `packages`, and of those whose only changes are updates of `built_against`,
    see reuse().
    """
    project = prepared_project(packages)
    with project.exclusive():
        ours = _ours(project, built_against)
        sources = upstream_sources(project, [d for d in built_against if d not in ours])  # first, as it may lock them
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
                warn(f"{name}: new package. No build to reuse from {branch}.")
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
        package_argument("Packages to reuse or restore. With --from, omit to consider all packages."),
    ] = None,
    built_against: Annotated[
        list[str] | None,
        typer.Option(
            "--built-against",
            help="Reuse builds affected only by updates to this dependency. Accepts project or upstream source and "
            "binary names. Repeatable.",
            show_default=False,
        ),
    ] = None,
    revision: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Restore builds from a first-parent commit on the main branch. The original build keys must match "
            "the current inputs.",
            show_default=False,
        ),
    ] = None,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Check build IDs as --locked does. Verify that the main remote has trusted, signed copies of all "
            "restored builds for all their architectures.",
        ),
    ] = False,
) -> None:
    """Keep the main branch builds of packages whose changes don't need a rebuild.

    Use this when an update preserves compatibility, for example an ABI-compatible security fix. Explain why the
    build is still valid in your commit.

    Named packages keep their builds unless their own directories changed. With --built-against, packages whose only
    changes are updates to the specified dependencies also keep their builds. Their dependents can also keep their
    builds if nothing else changed. The build IDs record the accepted inputs until they change again.

    After a revert, use --from to restore matching builds from an earlier commit. Use --check before merging.
    """
    if check or revision:
        if built_against or (check and (packages or revision)):
            if check and revision:
                msg = "Choose either --check to verify build IDs or --from to restore builds."
            elif check and packages:
                msg = "--check verifies all build IDs. Omit package names."
            else:
                msg = f"Omit --built-against when using {'--check' if check else '--from'}."
            raise typer.BadParameter(msg)
        _check() if check else _restore(packages or [], revision or "")
        return
    if not (packages or built_against):
        msg = "Specify packages or use --built-against, --from or --check."
        raise typer.BadParameter(msg)
    _keep(packages or [], built_against or [])
