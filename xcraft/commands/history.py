"""xcraft history."""

from __future__ import annotations

import re
from typing import Annotated

from xcraft import process
from xcraft.buildenv.buildlock import builds_path, toml_key
from xcraft.commands import package_argument
from xcraft.process import git
from xcraft.project import Project


def history(package: Annotated[str, package_argument("Package whose commits to show.")]) -> None:
    """Show the commits changing a package: those of its directory, and of its lines in xcraft.builds, its build IDs and
    what its builds recorded.
    """
    project = Project.find()
    root = str(project.root)
    regex = "^" + re.sub(r"([.+*?^$()\[\]{}|\\])", r"\\\1", toml_key(package)) + r"\."

    def commits(*args: str) -> list[str]:
        return git("-C", root, "log", "--no-show-signature", "--format=%H", *args).split()

    changing = {
        *commits("--", *(f"{repo}/{package}" for repo in project.config.repositories)),
        *commits("-G", regex, "--", builds_path(project).name),
    }
    # in the order of git log, children first
    if shown := [c for c in commits() if c in changing]:
        process.run(["git", "-C", root, "log", "--no-walk=unsorted", *shown])
