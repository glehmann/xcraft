"""xcraft shell."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from xcraft.builds import rpmbuild
from xcraft.commands import Arch, Maintenance, complete_package, prepared_project, unprepared_project
from xcraft.machines import builders
from xcraft.project import Project


def package_of(project: Project, given: str) -> str:
    """Return the package `given`, by name, or by a path in its directory, like ``.`` in it."""
    if given in project.package_dirs:
        return given
    path = Path(given).resolve()
    if name := next((n for n, d in project.package_dirs.items() if path.is_relative_to(d.resolve())), None):
        return name
    msg = f"{given} is neither a package nor in the directory of one"
    raise typer.BadParameter(msg)


def shell(
    package: Annotated[
        str,
        typer.Argument(
            help="Package, or a path in its directory, like . in it.",
            show_default=False,
            autocompletion=complete_package,
        ),
    ],
    arch: Arch = None,
    local: Annotated[
        bool,
        typer.Option("--local", help="On this machine, rather than on the builder of the architecture, if any."),
    ] = False,
    _maintenance: Maintenance = None,
) -> None:
    """Open a shell in the build environment of a package, its sources prepared, where rpmbuild -ba SPECS/<spec> builds
    it, with network access.

    Its build dependencies are installed, and its sources prepared. The build tree is .xcraft/build/<package>/ on the
    host, where its files can be edited, and its packages are. The builds run in the root of the image, whose shell is
    root, and dnf install installs there the other pinned upstream packages, and ours, and dnf --enablerepo='*' install
    those of the upstream repositories not pinned yet, to try them: a BuildRequires on them pins them.

    On the builder of the architecture, if any, see $XCRAFT_BUILDERS, unless --local: in a copy of the checkout there,
    whose build tree it keeps, like xcraft build.
    """
    name = package_of(Project.find(arch), package)
    if not local and (host := builders.builders().get((project := unprepared_project([name], arch=arch)).arch)):
        if code := builders.shell(project, host, name):
            raise typer.Exit(code)
        return
    project = prepared_project([name], arch=arch)
    with project.exclusive():
        rpmbuild.shell(project, name)
