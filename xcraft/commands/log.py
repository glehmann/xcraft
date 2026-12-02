"""xcraft log."""

from __future__ import annotations

import glob
import re
from collections import deque
from typing import TYPE_CHECKING, Annotated

import typer

from xcraft.builds import buildkey, progress
from xcraft.builds.cache import cached_build
from xcraft.builds.devbuilds import dev_keys
from xcraft.commands import Arch, Dev, Final, Maintenance, dev_ident, package_argument, prepared_project
from xcraft.display import follow_log, in_step, log_step, log_steps, page_log, print_log_line, running_step
from xcraft.project import Project

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

# completed without the log of the package: click does not parse the package
# argument when completing the value of an option
_STEPS = ["prep", "generate_buildrequires", "conf", "build", "install", "check", "doc", "license", "clean", "last"]


def _complete_step(incomplete: str) -> list[str]:
    return [step for step in _STEPS if step.startswith(incomplete)]


def _read_lines(path: Path) -> Iterator[str]:
    """Yield the lines of `path`, if it exists, read as needed: logs can be large."""
    if path.exists():
        with path.open(errors="replace") as f:
            yield from (line.rstrip("\n") for line in f)


def _complete_lines(path: Path) -> tuple[list[str], int]:
    """Return the complete lines of `path`, if it exists, and where they end, to follow it from there."""
    text = path.read_bytes() if path.exists() else b""
    end = text.rfind(b"\n") + 1
    return [line.decode(errors="replace") for line in text[:end].split(b"\n")[:-1]], end


def _ready_log(
    ctx: typer.Context, project: Project, package: str, dev: str | None, *, final: bool, arch: str | None
) -> Path | None:
    """Return the log of the build of `package` ready for its inputs, built here or fetched, if any."""
    if not any(project.state.glob(f"cache/builds/*/*/{glob.escape(package)}/*/build.log")):
        return None  # without preparing the project, which may run containers
    project = prepared_project([package], arch=arch)
    if project.packages[package].error:
        return None
    key = dev_keys(project, dev_ident(ctx, dev, final=final), buildkey.directories(project))[0][package]
    return log if (log := cached_build(project, package, key) / "build.log").exists() else None


def log(
    ctx: typer.Context,
    package: Annotated[str, package_argument("Package whose build log to show.")],
    step: Annotated[
        str | None,
        typer.Option(
            help="Only show this rpmbuild step: prep, build, install..., or last, the last one run.",
            autocompletion=_complete_step,
        ),
    ] = None,
    grep: Annotated[str | None, typer.Option(help="Only show the lines matching a regular expression.")] = None,
    last: Annotated[
        int | None, typer.Option("--last", "-n", help="Only show the last lines.", show_default=False)
    ] = None,
    follow: Annotated[
        bool, typer.Option("--follow", "-f", help="Show the lines added by a running build, until it ends.")
    ] = False,
    dev: Dev = None,
    final: Final = False,
    arch: Arch = None,
    _maintenance: Maintenance = None,
) -> None:
    """Show the build log of a package: of its current build, built here or fetched, or else of its last attempt here,
    like a failed or running one, which --follow follows.
    """
    project = Project.find(use=False)  # following a build, during xcraft clean
    path = (None if follow else _ready_log(ctx, project, package, dev, final=final, arch=arch)) or project.log(package)
    if not path.exists() and not follow:
        msg = f"{package} has no build log"
        raise RuntimeError(msg)
    lines: Iterable[str]
    lines, offset = _complete_lines(path) if follow else (_read_lines(path), 0)
    running = None
    if step:
        all_lines = list(lines)
        running = running_step(all_lines)
        if not (lines := log_step(all_lines, step)) and not follow:  # which may come
            msg = f"no {step} step in the build log of {package}. It has: {', '.join(log_steps(all_lines)) or 'none'}"
            raise RuntimeError(msg)
    if grep:
        lines = (line for line in lines if re.search(grep, line))
    if last:
        lines = deque(lines, maxlen=last)
    if not follow:
        page_log(lines)
        return
    for line in lines:
        print_log_line(line)
    added = follow_log(path, offset, lambda: progress.building(project, package))
    for line in in_step(added, step, running) if step else added:
        if not grep or re.search(grep, line):
            print_log_line(line)
