"""xcraft timings."""

from __future__ import annotations

import json
import statistics
import time
from datetime import datetime
from typing import Annotated

import typer
from rich.table import Table

from xcraft.display import console, duration, print_wide
from xcraft.project import Project
from xcraft.timings import FILE, generic


def _seconds(value: float) -> str:
    """Return the duration `value`, in tenths of seconds under a minute."""
    return f"{value:.1f}s" if value < 60 else duration(value)  # noqa: PLR2004, a minute


def _table(title: str, durations: dict[str, list[float]], top: int) -> Table:
    """Return the table of the `durations` by name, the `top` longest in total first."""
    table = Table(title, "runs", "median", "p90", "max", "total", box=None, pad_edge=False, header_style="bold")
    for name, values in sorted(durations.items(), key=lambda item: -sum(item[1]))[:top]:
        ordered = sorted(values)
        p90 = ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))]
        table.add_row(
            name, str(len(values)), *map(_seconds, (statistics.median(values), p90, ordered[-1], sum(values)))
        )
    return table


def timings(
    days: Annotated[float, typer.Option(help="Read the commands of the last days.")] = 7,
    command: Annotated[
        str | None, typer.Option(help="Show the steps of this command only, like status.", show_default=False)
    ] = None,
    top: Annotated[int, typer.Option(help="Show this many steps, the longest in total first.")] = 30,
) -> None:
    """Show what the commands of the project spent their time on: by command, then by step, the longest in total
    first, with their numbers of runs and their median, 90th percentile and longest durations.

    Each command records the durations of the steps it shows, of the phases of the resolutions, and its own, in
    .xcraft/logs/timings.jsonl. The steps of the same kind are grouped, their architectures, hashes and numbers aside.
    """
    path = Project.find(use=False).state / "logs" / FILE
    since = time.time() - days * 86400
    commands: dict[str, list[float]] = {}
    steps: dict[str, list[float]] = {}
    for line in path.read_text().splitlines() if path.exists() else []:
        try:
            run = json.loads(line)
            if datetime.fromisoformat(run["time"]).timestamp() < since:
                continue
        except (ValueError, KeyError):  # a line cut by a full disk
            continue
        name = next((a for a in run["args"] if not a.startswith("-")), "")
        if command and name != command:
            continue
        commands.setdefault(name, []).append(run["seconds"])
        for step in run["steps"]:
            steps.setdefault(generic(step["step"]), []).append(step["seconds"])
    if not commands:
        console.print(f"no timings in the last {days:g} days" + (f" of xcraft {command}" if command else ""))
        return
    print_wide(_table("command", commands, len(commands)))
    console.print()
    print_wide(_table("step", steps, top))
