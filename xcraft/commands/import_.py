"""xcraft import."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from xcraft import process
from xcraft.buildenv import resolution
from xcraft.commands import complete_package
from xcraft.display import COMMAND, activity, console, download_progress, warn
from xcraft.packaging.importer import DEFAULT_URL, import_history, import_srpm
from xcraft.process import git
from xcraft.project import Project

if TYPE_CHECKING:
    from collections.abc import Callable


def _names(project: Project, sources: list[str], repo: str, url: str | None) -> list[str]:
    """Return the names of the packages of `sources`, checking them with the other arguments."""
    names = [
        s.rsplit("/", 1)[-1].removesuffix(".src.rpm").rsplit("-", 2)[0] if s.endswith(".src.rpm") else s
        for s in sources
    ]
    if bad := [name for name in [*names, repo] if not re.fullmatch(r"[A-Za-z0-9][\w.+-]*", name)]:
        msg = f"not package names: {', '.join(map(repr, bad))}"
        raise typer.BadParameter(msg)
    if repo not in project.config.repositories:
        msg = f"{repo} is not a repository of the project: {', '.join(project.config.repositories)}"
        raise typer.BadParameter(msg)
    if url and len(sources) > 1:
        msg = "--url applies to a single package"
        raise typer.BadParameter(msg)
    return names


def _imported_histories(project: Project) -> dict[str, list[str]]:
    """Return the import branches of histories, by package, without those whose latest commit is a source RPM."""
    fields = "%(refname:lstrip=3) %(contents:trailers:key=Imported-from,valueonly,separator=%2C)"
    heads = git("-C", str(project.root), "for-each-ref", f"--format={fields}", "refs/heads/import/")
    histories: dict[str, list[str]] = {}
    for head, *trailer in sorted(line.split() for line in heads.splitlines()):
        if trailer:  # which only the commits of histories have
            pkg, _, name = head.partition("/")
            histories.setdefault(pkg, []).append(name)
    return histories


def _download(source: str, work: Path, on_line: Callable[[str], None]) -> Path:
    if "://" not in source:
        return Path(source).absolute()
    path = work / source.rsplit("/", 1)[-1]
    process.download(source, path, download_progress(on_line, f"downloading {path.name}: "))
    return path


def import_(
    sources: Annotated[
        list[str] | None,
        typer.Argument(
            help="Packages, or source RPMs: their path, or URL.", show_default=False, autocompletion=complete_package
        ),
    ] = None,
    url: Annotated[
        str | None,
        typer.Option(help="Packaging repository to import from; the package's one in xcp-ng-rpms by default."),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option(
            help="Branch to import, or to import the source RPMs into. Defaults to the branches, or the srpm_branch, "
            "of \\[import] in xcraft.toml."
        ),
    ] = None,
    repo: Annotated[
        str,
        typer.Option(
            help="Project directory of the new packages, like base; the packages already imported stay where they are."
        ),
    ] = "base",
    all_: Annotated[
        bool, typer.Option("--all", help="Import again all the packages imported from a history, on their branches.")
    ] = False,
) -> None:
    r"""Import the history of packages, or source RPMs, into the branches import/<pkg>/<branch>, for the project to
    merge with git merge.

    A package is imported with the history of its packaging repository, on the branches of \[import] in xcraft.toml,
    rewritten the same way each time, so importing again adds the new commits on top. A source RPM, like XenServer's, is
    imported as a new commit of the srpm_branch of \[import], or of --branch.
    """
    project = Project.find()
    imports = project.config.import_
    srpm_branch = branch or imports.srpm_branch
    imported: dict[str, list[str]] = {}
    if all_ and sources:
        msg = "--all imports all the packages: give it or packages"
        raise typer.BadParameter(msg)
    if all_:
        imported = _imported_histories(project)
        sources = list(imported)
    if not sources:
        msg = "no package has an import branch of a history" if all_ else "no package given"
        raise typer.BadParameter(msg)
    names = _names(project, sources, repo, url)
    with project.exclusive():
        if any(source.endswith(".src.rpm") for source in sources):
            resolution.prepare(project, roots=False)  # for the build environment, which unpacks them
        for i, (source, name) in enumerate(zip(sources, names, strict=True), 1):
            pkg_dir = project.package_dirs.get(name, project.root / repo / name)
            missing: list[str] = []
            with project.tmp_dir("import") as work, activity(f"[{i}/{len(sources)}] importing {source}") as on_line:
                if not source.endswith(".src.rpm"):
                    branches = [branch] if branch else imported.get(name, imports.branches)
                    heads, missing = import_history(project, pkg_dir, url or DEFAULT_URL.format(name=name), branches)
                elif commit := import_srpm(
                    project, _download(source, work, on_line), pkg_dir, srpm_branch, on_line=on_line
                ):
                    heads = {srpm_branch: commit}
                else:
                    heads = {}
                    console.print(f"[bold]{name}[/]: import/{name}/{srpm_branch} has the content of {source} already")
            for head, commit in heads.items():
                console.print(f"[bold]{name}[/]: import/{name}/{head} at {commit[:12]}")
            for filename in missing:
                lfs = shutil.which("git-lfs")
                warn(
                    f"{name}: {filename} is neither in the source cache, nor in the remote storage"
                    f"{', nor in git LFS' if lfs else ''}, so the builds of the import can't get it"
                    f"{'' if lfs else ': install git-lfs, to fetch it from git LFS'}"
                )
    console.print(f"merge them into the project with [{COMMAND}]git merge import/<pkg>/<branch>[/]")
