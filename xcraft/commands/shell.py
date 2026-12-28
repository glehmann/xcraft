"""xcraft shell."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from xcraft.builds import rpmbuild
from xcraft.commands import Arch, Local, package_argument, prepared_project, unprepared_project
from xcraft.machines import builders
from xcraft.project import Project


def package_of(project: Project, given: str) -> str:
    """Return the package `given`, by name, or by a path in its directory, like ``.`` in it."""
    if given in project.package_dirs:
        return given
    path = Path(given).resolve()
    if name := next((n for n, d in project.package_dirs.items() if path.is_relative_to(d.resolve())), None):
        return name
    msg = f"{given} does not identify a package. Specify its name or a path inside its directory."
    raise typer.BadParameter(msg)


def shell(
    package: Annotated[
        str, package_argument("Package name or path inside its directory. Use . for the current directory.")
    ],
    arch: Arch = None,
    local: Local = False,
) -> None:
    """Open a shell in a package's build environment.

    xcraft prepares sources and installs build dependencies. Network access is enabled. Edit files under
    .xcraft/build/<package>/ on the build host and run rpmbuild -ba SPECS/<spec> in the shell.

    Run root to open a shell in the build root. Use dnf install for project or pinned packages. To try an unpinned
    package, run dnf --enablerepo='*' install <package>. Add a BuildRequires entry to pin it.

    If a builder is configured, the shell runs in a copy of the checkout on that builder unless you use --local. The
    RPMs go into the build tree, which the builder keeps.
    """
    name = package_of(project := Project.find(arch), package)
    if not local and (host := builders.builders().get(project.arch)):
        if code := builders.shell(unprepared_project([name], arch=arch), host, name):
            raise typer.Exit(code)
        return
    project = prepared_project([name], arch=arch)
    with project.exclusive():
        rpmbuild.shell(project, name)
