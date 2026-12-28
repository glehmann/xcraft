"""xcraft link and xcraft unlink."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.builds.rpmbuild import remove_tree
from xcraft.commands import package_argument, package_of_repo
from xcraft.display import console
from xcraft.packaging import links
from xcraft.process import git
from xcraft.project import Project


def link(
    trees: Annotated[list[Path] | None, typer.Argument(help="Local Git working trees.", show_default=False)] = None,
    package: Annotated[
        str | None,
        typer.Option(
            help="Set the package for a single tree. Defaults to the name inferred from the repository.",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Link local Git trees to packages or list active links.

    With no arguments, show the links in this checkout. Linking a tree does not start a build.

    Future development builds use the tree in place of the main archive and patches. They include uncommitted
    changes, skip ignored files and keep sources between builds. The spec still sets the version.

    Final builds and publications reject linked trees. You can still upload source archives with xcraft push
    sources. Run xcraft unlink PACKAGE to remove a link. See docs/builds.md.
    """
    project = Project.find()
    if package and len(trees or []) != 1:
        msg = "Specify exactly one source tree with --package."
        raise typer.BadParameter(msg)
    for tree in trees or []:
        try:
            root = Path(git("-C", str(tree), "rev-parse", "--show-toplevel"))
        except subprocess.CalledProcessError as e:
            msg = f"{tree} is not a Git working tree."
            raise typer.BadParameter(msg) from e
        name = package_of_repo(project, root, package)
        with project.exclusive():  # not under a build, nor a shell
            linked = links.links(project)
            # unlinked first: interrupted here, no build would take the new tree with the build tree of the other files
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
        console.print("No packages are linked.")


def unlink(
    packages: Annotated[
        list[str] | None, package_argument("Packages to unlink. Omit to remove all links in this checkout.")
    ] = None,
) -> None:
    """Switch packages back to their source archives and patches."""
    project = Project.find()
    with project.exclusive():
        linked = links.links(project)
        if unknown := sorted(set(packages or []) - linked.keys()):
            msg = f"These packages have no linked source tree: {', '.join(unknown)}"
            raise typer.BadParameter(msg)
        unlinked = packages or list(linked)
        links.save(project, {n: t for n, t in linked.items() if n not in unlinked})
    console.print(f"Unlinked packages: {', '.join(unlinked)}" if unlinked else "No packages are linked.")
