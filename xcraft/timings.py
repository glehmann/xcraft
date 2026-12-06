"""What the commands spend their time on, after real use: the duration of each step they show, see display.activity(),
and of resolve.py's phases, and of the whole command, appended once it ends, as one JSON line, to the timings of the
project it used, .xcraft/logs/timings.jsonl, which xcraft timings summarizes.

Recording never fails a command: a timing it cannot write is lost.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

FILE = "timings.jsonl"

_steps: list[dict[str, object]] = []
_lock = threading.Lock()
_started = time.monotonic()
_logs: list[Path] = []


def use(logs: Path) -> None:
    """Append the timings of this command to the directory `logs`, of the first project it uses."""
    if not _logs:
        _logs.append(logs)


def record(step: str, seconds: float, package: str | None = None) -> None:
    """Record that the `step`, of the `package` if any, took `seconds`."""
    with _lock:
        _steps.append({"step": step, "seconds": round(seconds, 3), **({"package": package} if package else {})})


def save(args: list[str], code: int) -> None:
    """Append the steps recorded, and the duration of the command of the arguments `args`, which exits with `code`, to
    the timings of its project, if it used one.
    """
    if not _logs:
        return
    run = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "args": args,
        "seconds": round(time.monotonic() - _started, 3),
        "exit": code,
        "steps": _steps,
    }
    try:
        _logs[0].mkdir(parents=True, exist_ok=True)
        # one write of one line: those of concurrent commands do not mix
        f = os.open(_logs[0] / FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(f, (json.dumps(run) + "\n").encode())
        finally:
            os.close(f)
    except OSError:
        pass


_GENERIC = [
    (re.compile(r"\b(x86_64_v2|x86_64|aarch64)\b"), "<arch>"),
    (re.compile(r"\b[0-9a-f]{12,}\b"), "<hash>"),
    (re.compile(r"\d+(\.\d+)?"), "<n>"),
]


def generic(step: str) -> str:
    """Return the `step` without what changes between its runs, like its architectures and numbers, to group them."""
    for pattern, replacement in _GENERIC:
        step = pattern.sub(replacement, step)
    return step
