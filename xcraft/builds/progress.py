"""What a running build tells the other commands, by files in .xcraft/build/: the package it builds, and those still
to build.
"""

from __future__ import annotations

import fcntl
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from xcraft.project import Project


@contextmanager
def _marking(path: Path) -> Generator[None]:
    """Mark what runs in the context with `path`, locked meanwhile: the kernel releases the lock when the process ends,
    however it does, and another process can take the same pid, which a pid in the file would not tell apart.
    """
    with path.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def _marked_text(path: Path) -> str | None:
    """Return the text of the marker `path` while what it marks runs, see _marking(), or None."""
    try:
        with path.open() as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return f.read()
    except OSError:
        pass
    return None


def _turn_file(project: Project, name: str) -> Path:
    return project.state / "build" / f"{name}.turn"


def _queue_file(project: Project) -> Path:
    return project.state / "build" / ".queue"  # not a package name


@contextmanager
def turn(project: Project, name: str) -> Generator[None]:
    """Mark `name` as being built during its turn: from the resolutions before its build, to the recording after it."""
    with _marking(_turn_file(project, name)):
        yield


def building(project: Project, name: str) -> bool:
    """Return whether `name` is being built."""
    return _marked_text(_turn_file(project, name)) is not None


@contextmanager
def queue(project: Project) -> Generator[None]:
    """Mark a build as running during the context, with the packages it is still to build, see write_queue()."""
    _queue_file(project).parent.mkdir(parents=True, exist_ok=True)
    with _marking(_queue_file(project)):
        yield


def write_queue(project: Project, names: list[str]) -> None:
    """Write `names` as the packages the running build is still to build, after the current one, in order."""
    _queue_file(project).write_text("".join(f"{n}\n" for n in names))


def queued(project: Project) -> list[str]:
    """Return the packages a running build is still to build, after the current one, in order."""
    return text.split() if (text := _marked_text(_queue_file(project))) else []
