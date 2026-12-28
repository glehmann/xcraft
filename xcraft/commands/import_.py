"""xcraft import."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich.markup import escape

from xcraft import process
from xcraft.buildenv import resolution
from xcraft.commands import package_argument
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
        msg = f"Invalid package names: {', '.join(map(repr, bad))}"
        raise typer.BadParameter(msg)
    if repo not in project.config.repositories:
        msg = f"Unknown project repository: {repo}. Choose from: {', '.join(project.config.repositories)}"
        raise typer.BadParameter(msg)
    if url and len(sources) > 1:
        msg = "Specify exactly one package with --url."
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
        list[str] | None, package_argument("Package names, local source RPM paths or source RPM URLs.")
    ] = None,
    url: Annotated[
        str | None,
        typer.Option(help="Import one package from this repository. Defaults to its repository in xcp-ng-rpms."),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option(
            help="Select the branch to import, or the destination branch for source RPMs. Defaults to branches or "
            "srpm_branch in \\[import] in xcraft.toml."
        ),
    ] = None,
    repo: Annotated[
        str,
        typer.Option(help="Put new packages in this project directory. Existing packages stay in place."),
    ] = "base",
    all_: Annotated[
        bool,
        typer.Option(
            "--all",
            help="Refresh previously imported repository histories on their import branches. Omit source arguments.",
        ),
    ] = False,
) -> None:
    r"""Import package history or source RPMs into separate branches.

    Imports go to import/<pkg>/<branch>. Merge the branch into the project with git merge when you are ready.
    Reimporting a packaging repository adds new commits to its rewritten history.

    For package names, xcraft reads the branches in \[import] in xcraft.toml. Each source RPM with new content adds
    a commit to srpm_branch, or to the branch given with --branch.
    """
    project = Project.find()
    imports = project.config.import_
    srpm_branch = branch or imports.srpm_branch
    imported: dict[str, list[str]] = {}
    if all_ and sources:
        msg = "Choose either --all or explicit package names or source RPMs."
        raise typer.BadParameter(msg)
    if all_:
        imported = _imported_histories(project)
        sources = list(imported)
    if not sources:
        msg = (
            "No previously imported repository histories found."
            if all_
            else "Specify a package name or source RPM, or use --all."
        )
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
                    console.print(
                        f"[bold]{name}[/]: import/{name}/{srpm_branch} already contains the files from {escape(source)}"
                    )
            for head, commit in heads.items():
                console.print(f"[bold]{name}[/]: import/{name}/{head} at {commit[:12]}")
            for filename in missing:
                lfs = shutil.which("git-lfs")
                missing_from = (
                    "the source cache, remote storage and Git LFS" if lfs else "the source cache and remote storage"
                )
                warn(
                    f"{name}: builds cannot retrieve {filename}. The file is missing from {missing_from}."
                    + ("" if lfs else " Install git-lfs to fetch it from Git LFS.")
                )
    console.print(f"To merge an import into the project, run [{COMMAND}]git merge import/<pkg>/<branch>[/]")
