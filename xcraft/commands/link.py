"""xcraft link and xcraft unlink."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.builds.rpmbuild import remove_tree
from xcraft.display import console
from xcraft.packaging import links
from xcraft.packaging.patchset import guess_package, repo_name
from xcraft.process import git
from xcraft.project import Project


def _package(project: Project, tree: Path, package: str | None) -> str:
    """Return the package to link to `tree`: `package`, or the one named after its repository."""
    name = repo_name(tree)
    if not (package := package or (name if name in project.package_dirs else guess_package(name, project.parsed))):
        msg = f"no package matches the repository {name}, give it with --package"
        raise typer.BadParameter(msg)
    if package not in project.package_dirs:
        msg = f"unknown package: {package}"
        raise typer.BadParameter(msg)
    return package


def link(
    trees: Annotated[
        list[Path] | None, typer.Argument(help="Git trees of the projects of packages.", show_default=False)
    ] = None,
    package: Annotated[
        str | None,
        typer.Option(
            help="Package of the tree. Guessed from the name of its repository by default.", show_default=False
        ),
    ] = None,
) -> None:
    """Make the next builds of packages take local git trees of their projects, as they are, rather than their archives
    and patches; without trees, show the linked packages.

    Nothing is built. Their development builds take the files of the tree, committed or not, but those git ignores,
    rather than their main archive and patches, and keep the directory of their sources from one build to the next, for
    incremental builds. Their versions are those of their specs. Until xcraft unlink, for this checkout only: the final
    builds, publish and push refuse them. See docs/builds.md.
    """
    project = Project.find()
    if package and len(trees or []) != 1:
        msg = "--package needs a single source tree"
        raise typer.BadParameter(msg)
    for tree in trees or []:
        try:
            root = Path(git("-C", str(tree), "rev-parse", "--show-toplevel"))
        except subprocess.CalledProcessError as e:
            msg = f"{tree} is not a git tree"
            raise typer.BadParameter(msg) from e
        name = _package(project, root, package)
        with project.exclusive():  # not under a build, nor a shell
            linked = links.links(project)
            if linked.get(name) != root:  # what a build left, of other files than the tree's
                links.save(project, {n: t for n, t in linked.items() if n != name})
                remove_tree(project, name)
                links.save(project, linked | {name: root})
        console.print(f"[bold]{name}[/]: linked to {escape(str(root))}")
    if trees:
        return
    linked = links.links(project)
    for name, path in linked.items():
        state = git("-C", str(path), "describe", "--tags", "--always", "--dirty", "--abbrev=12")
        console.print(f"[bold]{name}[/] ← {escape(str(path))} {escape(state)}")
    if not linked:
        console.print("no package linked")


def unlink(
    packages: Annotated[list[str] | None, typer.Argument(help="Packages, all by default.", show_default=False)] = None,
) -> None:
    """Make the next builds of packages take their archives and patches again, rather than their linked trees."""
    project = Project.find()
    with project.exclusive():
        linked = links.links(project)
        if unknown := sorted(set(packages or []) - linked.keys()):
            msg = f"not linked to a source tree: {', '.join(unknown)}"
            raise typer.BadParameter(msg)
        unlinked = packages or list(linked)
        links.save(project, {n: t for n, t in linked.items() if n not in unlinked})
    console.print(f"unlinked {', '.join(unlinked)}" if unlinked else "no package linked")
