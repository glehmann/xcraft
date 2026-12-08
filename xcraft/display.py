"""Terminal output: the activities of the commands, their messages, and the rpmbuild logs, colorized."""

from __future__ import annotations

import contextlib
import contextvars
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import TYPE_CHECKING

from rich.console import Console, ConsoleDimensions, Group
from rich.highlighter import Highlighter
from rich.live import Live
from rich.measure import Measurement
from rich.progress import Progress, ProgressColumn, SpinnerColumn, Task, TextColumn
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Column, Table
from rich.text import Text

from xcraft import process, timings

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator
    from pathlib import Path

COMMAND = "cyan"
"""The style of the xcraft commands in the output, which the messages tell to run, see known_commands()."""
HINT = "bold green"
"""The style of the prefix of the hints, see hint()."""


class _Commands(Highlighter):
    """The xcraft commands in the output: xcraft, then its subcommands and options, as the command line has them."""

    pattern: re.Pattern[str] | None = None

    def highlight(self, text: Text) -> None:
        if self.pattern:
            text.highlight_regex(self.pattern, COMMAND)


_commands = _Commands()


def known_commands(names: Iterable[str]) -> None:
    """Highlight the xcraft commands in the output, those of the subcommands `names`, with their options."""
    alternatives = "|".join(re.escape(n) for n in sorted(set(names), key=len, reverse=True))
    _commands.pattern = re.compile(rf"\bxcraft(?: (?:{alternatives}|--?[a-z][\w-]*)\b)+")


def hint(before: str, command: str = "", after: str = "") -> None:
    """Print a hint of what to do next, `before`, then a command to run, `command`, whole in the style of the commands,
    with its arguments, then `after`, on stderr with the other messages, apart from the results.
    """
    messages.print(Text.assemble(("hint: ", HINT), before, (command, COMMAND), after))


def warn(text: str) -> None:
    """Print the warning `text`, of rich markup, after `warning:` in yellow, on stderr, apart from the results."""
    messages.print(f"[yellow]warning:[/] {text}")


# no wrapping, for logs and pipes; the progress and the pager on a terminal only, even when FORCE_COLOR makes the
# output of CI coloured, like a terminal's: its logs would have each frame of the progress, with cursor movements
console = Console(highlighter=_commands, soft_wrap=True, force_interactive=None if sys.stdout.isatty() else False)
"""The results of the commands, on stdout, for others to read too, like JSON, Markdown or the tables: see messages."""


class _Messages(Console):
    """The messages' console, one column narrower than the terminal: some terminals wrap a line of the full width,
    leaving the progress of the activities behind it, and clearing only the line it started.
    """

    @property
    def size(self) -> ConsoleDimensions:
        size = super().size
        return ConsoleDimensions(max(1, size.width - 1), size.height)

    @size.setter
    def size(self, new_size: tuple[int, int]) -> None:
        self._width, self._height = new_size


messages = _Messages(
    stderr=True, highlighter=_commands, soft_wrap=True, force_interactive=None if sys.stderr.isatty() else False
)
"""The messages, on stderr: the progress of the activities, the logs of --debug, and the errors, apart from the
results, on stdout."""


def print_wide(table: Table) -> None:
    """Print `table` with one line by row, for grep, even wider than the terminal."""
    width = console.width
    console.width = max(width, Measurement.get(console, console.options.update(width=10_000), table).maximum)
    try:
        console.print(table)
    finally:
        console.width = width


def changed_version(old: str, new: str) -> tuple[Text, Text]:
    """Return the versions `old` and `new`, with the numbers and words that differ between them highlighted, in their
    versions, then in their releases.
    """
    texts = Text(), Text()
    for parts in zip(old.partition("-"), new.partition("-"), strict=True):
        for words in zip_longest(*(re.findall(r"\d+|[^\W\d_]+|.", part) for part in parts), fillvalue=""):
            for text, word, style in zip(texts, words, ("bold magenta", "bold green"), strict=True):
                text.append(word, "" if words[0] == words[1] else style)
    return texts


_LOG_INTERVAL = 30
_STILL_INTERVAL = 60

_STEP_RE = re.compile(r"^Executing\(%(\w+)\):")
_ERROR_RE = re.compile(r"\b(?:error|errors):|\bFAILED\b", re.IGNORECASE)
_WARNING_RE = re.compile(r"\b(?:warning|warnings):", re.IGNORECASE)
_RPMBUILD_DIAGNOSTICS_RE = re.compile(r"^RPM build (?:warnings?|errors?):\s*$")
# the errors, of rpm or the build tools, and rpm's warnings, not the many ones of the compilers
_DIAGNOSTIC_RE = re.compile(r"\b(?:error|errors):|\bFAILED\b|^warning:")
_RULES = [
    (_ERROR_RE, "bold red"),
    (_WARNING_RE, "yellow"),
    # those of rpmlint, after the file or package and its line
    (re.compile(r"(?<=: )E:(?= )"), "bold red"),
    (re.compile(r"(?<=: )W:(?= )"), "yellow"),
    (re.compile(r"Executing\(%\w+\)"), "bold cyan"),
    (re.compile(r"^\+\s+.*"), "dim cyan"),
    (re.compile(r"Wrote:\s+\S+\.rpm"), "bold green"),
    (re.compile(r"Processing files:|Finding Provides:|Finding Requires"), "magenta"),
]


def _colorize(line: str) -> Text:
    text = Text.from_ansi(line.rstrip("\n"))
    for pattern, style in _RULES:
        for m in pattern.finditer(text.plain):
            text.stylize(style, m.start(), m.end())
    return text


def in_ci() -> bool:
    """Return whether the output is a log of CI: not a terminal, with CI set, like GitHub Actions and others do."""
    return not messages.is_interactive and bool(os.environ.get("CI"))


def print_log_line(line: str) -> None:
    """Print a line of build log with colors, keeping the ones of the build tools."""
    console.print(_colorize(line))


_TAG_STYLES = ["cyan", "magenta", "green", "blue", "bright_cyan", "bright_magenta", "bright_green", "bright_blue"]


def _tagged_line(tag: str, width: int, line: str | Text) -> Text:
    """Return a line of build log after `tag`, padded to `width`, colored as xcraft log colors it, or `line` already
    colored: the style of the tag only, the name and its bar. Without `tag`, the line alone.
    """
    text = line if isinstance(line, Text) else _colorize(line)
    style = _TAG_STYLES[sum(tag.encode()) % len(_TAG_STYLES)]
    return Text.assemble((f"{tag.ljust(width)} |", style), " ", text) if tag else text


def print_log_lines(lines: Iterable[str | Text], tag: str = "", width: int = 0) -> None:
    """Print lines of build log with colors, after `tag`, if any, see tagged(), at once: not mixed with those of other
    builds running meanwhile; among the messages, like the end of the log of a failed build, not to pipe.
    """
    messages.print(Text("\n").join(_tagged_line(tag, width, line) for line in lines))


def tagged(tag: str, width: int, out: Console = messages) -> Callable[[str], None]:
    """Return a function printing lines of build log after `tag`, padded to `width`, like docker compose: those of a
    build running with others, or of the findings of rpmlint, among the messages, or `out`, like the results for whole
    logs. Without `tag`, the lines alone.
    """
    return lambda line: out.print(_tagged_line(tag, width, line))


def diagnostics(on_line: Callable[[str], None]) -> Callable[[str], None]:
    """Return a function giving to `on_line` the errors and warnings among the lines of build log it gets.

    Those are the lines with ``error:`` or ``FAILED``, those of rpm's warnings, starting
    with ``warning:``, and the indented ones under the ``RPM build errors:`` and ``RPM
    build warnings:`` of rpmbuild.
    """
    under_rpmbuild = False

    def filter_line(line: str) -> None:
        nonlocal under_rpmbuild
        plain = Text.from_ansi(line).plain.rstrip()
        if _RPMBUILD_DIAGNOSTICS_RE.match(plain):
            under_rpmbuild = True
        elif not (under_rpmbuild and plain[:1].isspace()):
            under_rpmbuild = False
            if not _DIAGNOSTIC_RE.search(plain):
                return
        if plain.strip():
            on_line(line)

    return filter_line


def page_log(lines: Iterable[str]) -> None:
    """Show log lines with colors, through ``$PAGER`` (``less`` by default) when on a terminal and available.

    The lines are sent to the pager as they come, and not read anymore once it is quit.
    """
    pager = shlex.split(os.environ.get("PAGER", "less"))
    if not console.is_interactive or not pager or not shutil.which(pager[0]):
        for line in lines:
            print_log_line(line)
        return
    # like git: colors, no paging when the log fits on the screen
    env = {"LESS": "FRX", **os.environ}
    with (
        contextlib.suppress(BrokenPipeError),  # the pager was quit
        process.popen(pager, stdin=subprocess.PIPE, env=env) as proc,
    ):
        out = Console(file=proc.stdin, force_terminal=True, width=console.width, highlight=False, soft_wrap=True)
        for line in lines:
            out.print(_colorize(line))


def follow_log(path: Path, offset: int, running: Callable[[], bool], interval: float = 0.3) -> Iterator[str]:
    """Yield the lines of `path` from the `offset` on, as they are added, until `running()` is false and nothing is
    added anymore.
    """
    pending = b""
    while True:
        alive = running()  # before the size: what it adds last is read
        size = path.stat().st_size if path.exists() else 0
        if size < offset:  # a new build started over
            offset, pending = 0, b""
        if size == offset:
            if not alive:
                if pending:  # without an end of line
                    yield pending.decode(errors="replace")
                return
            time.sleep(interval)
            continue
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read()
        offset += len(data)
        *lines, pending = (pending + data).split(b"\n")
        yield from (line.decode(errors="replace") for line in lines)


def running_step(lines: list[str]) -> str | None:
    """Return the rpmbuild step running at the end of the `lines` of a log, if any."""
    return next((m.group(1) for line in reversed(lines) if (m := _STEP_RE.match(line))), None)


def in_step(lines: Iterable[str], step: str, running: str | None) -> Iterator[str]:
    """Yield those of the `lines` of a log, as they come, of the rpmbuild step `step`, or of all of them for the last
    one, the step `running` before them.
    """
    for line in lines:
        if m := _STEP_RE.match(line):
            running = str(m[1])
        if step in ("last", running):
            yield line


def log_steps(lines: list[str]) -> list[str]:
    """Return the names of the rpmbuild steps in a log, in order."""
    return list(dict.fromkeys(m.group(1) for line in lines if (m := _STEP_RE.match(line))))


def log_step(lines: list[str], step: str = "last") -> list[str]:
    """Return the lines of an rpmbuild step (``prep``, ``build``...), the last one by default.

    Lines before the first step are returned when the log has no step at all.
    """
    starts = [(i, m.group(1)) for i, line in enumerate(lines) if (m := _STEP_RE.match(line))]
    if not starts:
        return lines if step == "last" else []
    matching = [n for n, (_, name) in enumerate(starts) if step in ("last", name)]
    if not matching:
        return []
    n = matching[-1]
    return lines[starts[n][0] : starts[n + 1][0] if n + 1 < len(starts) else None]


def amount(size: int) -> str:
    """Return a size in bytes like 1.5 GiB, or 300 MiB below a GiB."""
    return f"{size / 2**30:.1f} GiB" if size >= 2**30 else f"{size / 2**20:.0f} MiB"


def duration(seconds: float) -> str:
    """Return a duration like 2m30s: hours and minutes, minutes and seconds, or seconds."""
    hours, rest = divmod(round(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}h{minutes:02}m" if hours else f"{minutes}m{seconds:02}s" if minutes else f"{seconds}s"


class _Elapsed(ProgressColumn):
    """The elapsed time, like the estimates of the durations."""

    def render(self, task: Task) -> Text:
        return Text(duration(task.elapsed or 0), style="progress.elapsed")


@contextlib.contextmanager
def _still(what: str, shown: Callable[[str], None] | None = None) -> Generator[Callable[[str], None]]:
    """Print every minute that `what` is still running, with the elapsed time and the last line given to the returned
    function, among the messages, or given to `shown`, like the lines of a build after the name of its package.
    """
    started, last, done = time.monotonic(), "", threading.Event()

    def update(line: str) -> None:
        nonlocal last
        last = Text.from_ansi(line).plain.strip()[:200]

    def report() -> None:
        while not done.wait(_STILL_INTERVAL):
            line = f"still {what} ({duration(time.monotonic() - started)}): {last}"
            if shown:
                shown(line)
            else:
                messages.print(f"  {line}", markup=False)

    thread = threading.Thread(target=report, daemon=True)
    thread.start()
    try:
        yield update
    finally:
        done.set()
        thread.join()


@contextlib.contextmanager
def activity(
    description: str,
    expected: float | None = None,
    *,
    log: bool = False,
    still: str | None = None,
    announced: bool = True,
    shown: Callable[[str], None] | None = None,
) -> Generator[Callable[[str], None]]:
    """Show `description` with the elapsed time, and the last line given to the returned function, see _shown(), and
    record how long it took, see xcraft.timings.
    """
    started, package = time.monotonic(), _package.get()
    try:
        with _shown(description, expected, log=log, still=still, announced=announced, shown=shown) as on_line:
            yield on_line
    finally:
        timings.record(Text.from_markup(description).plain, time.monotonic() - started, package and package[0])


@contextlib.contextmanager
def _shown(
    description: str,
    expected: float | None = None,
    *,
    log: bool = False,
    still: str | None = None,
    announced: bool = True,
    shown: Callable[[str], None] | None = None,
) -> Generator[Callable[[str], None]]:
    """Show `description` with the elapsed time, and the last line given to the returned function.

    With an `expected` duration in seconds, the board of the builds shows the elapsed time over it, see board(). In
    CI, it shows `description`, unless not `announced`, then every minute that it is still running, as `still` or
    `description`, with the elapsed time and the last line, even when no line came, given to `shown` if any. With
    `log`, other non-interactive output shows the phase and progress at most every 30 seconds. The activities of a
    package show after its name, see for_package().
    """
    if _board:
        with _board.line(description, expected) as on_line:
            yield on_line
        return
    if not messages.is_interactive:
        if in_ci() and not log:
            plain = Text.from_markup(description).plain
            if package := _package.get():  # after its name, like the lines of its build
                name, width = package
                plain, shown = plain.removesuffix(f" of {name}"), shown or tagged(name, width)
            if announced:
                (shown or messages.print)(plain if package else description)
            with _still(still or plain, shown) as on_line:
                yield on_line
            return
        if not log:
            yield lambda _: None
            return
        started = last = time.monotonic()
        lock = threading.Lock()
        messages.print(description)

        def update(line: str) -> None:
            nonlocal last
            with lock:
                if time.monotonic() - last >= _LOG_INTERVAL:
                    messages.print(f"{description}: {Text.from_ansi(line).plain.strip()}", markup=False)
                    last = time.monotonic()

        yield update
        messages.print(f"{description} finished in {duration(time.monotonic() - started)}")
        return
    with Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        _Elapsed(),
        # the space left, not to resize the other columns as the lines come
        TextColumn("{task.fields[line]}", style="dim", markup=False, table_column=Column(ratio=1, no_wrap=True)),
        console=messages,
        transient=True,
        expand=True,
    ) as progress:
        task = progress.add_task(description, line="")
        yield lambda line: progress.update(task, line=Text.from_ansi(line).plain.strip()[:100])


@dataclass
class _Line:
    """A line of a Board: an activity, its `step` and the `last` line it gave."""

    description: str
    expected: float | None
    started: float = field(default_factory=time.monotonic)
    step: str = ""
    last: str = ""


@dataclass
class Board:
    """The progress of activities running at the same time, like the builds, on a terminal, like cargo-nextest's: a
    main line, with the `title`, the elapsed time, a bar of the `done` part of the `total` expected duration, the
    `summary` and the time left, from `left`, or by `jobs` at once, then a line for each running activity, with its
    elapsed time over its expected one, its step, and the last line it gave. See board().
    """

    title: str
    total: float
    jobs: int
    left: Callable[[], float] | None = None
    """The time left, if known better than by the `total` left divided by the `jobs`."""
    done: float = 0
    summary: str = ""
    lines: dict[int, _Line] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)
    lock: threading.Lock = field(default_factory=threading.Lock)
    spinner: Spinner = field(default_factory=lambda: Spinner("dots"))

    @contextlib.contextmanager
    def line(self, description: str, expected: float | None = None) -> Generator[Callable[[str], None]]:
        """Show a line for `description`, as long as it runs, expected to last `expected` seconds, with the step and
        the last line given to the returned function: the steps of rpmbuild, like %build.
        """
        entry = _Line(description, expected)
        with self.lock:
            key = max(self.lines, default=0) + 1
            self.lines[key] = entry

        def update(line: str) -> None:
            plain = Text.from_ansi(line).plain.strip()
            if m := _STEP_RE.match(plain):
                entry.step = f"%{m[1]}"
            entry.last = plain[:200]

        try:
            yield update
        finally:
            with self.lock:
                del self.lines[key]

    def render(self) -> Group:
        """Return what the board shows now."""
        now = time.monotonic()
        with self.lock:
            lines = list(self.lines.values())
        # the running ones count for their elapsed time, up to what they are expected to take
        done = self.done + sum(min(now - e.started, e.expected) for e in lines if e.expected)
        if self.left:
            left = self.left()
        else:  # the work left by the builds at once, but no less than what the running ones are expected to take still
            running = max((e.expected - (now - e.started) for e in lines if e.expected), default=0)
            left = max(max(self.total - done, 0) / max(self.jobs, 1), running)
        main = Table.grid(padding=(0, 1))
        main.add_row(
            self.spinner.render(now),
            Text(self.title, style="bold"),
            Text(f"[{duration(now - self.started)}]", style="progress.elapsed"),
            ProgressBar(total=max(self.total, 1), completed=min(done, self.total), width=30, complete_style="blue"),
            Text.from_markup(self.summary + (f", ~{duration(left)} left" if self.total else "")),
        )
        width = max((Text.from_markup(e.description).cell_len for e in lines), default=0)
        elapsed = [duration(now - e.started) + (f" ~{duration(e.expected)}" if e.expected else "") for e in lines]
        elapsed_width = max(map(len, elapsed), default=0)
        rows = []
        for e, spent in zip(lines, elapsed, strict=True):
            over = e.expected is not None and now - e.started > e.expected
            description = Text.from_markup(e.description)
            description.pad_right(width - description.cell_len)
            row = Text.assemble(
                "    ",
                (f"[{spent:>{elapsed_width}}]", "yellow" if over else "progress.elapsed"),
                " ",
                description,
                " ",
                (f"{e.step:<10}", "cyan"),
                (e.last, "dim"),
            )
            row.no_wrap, row.overflow = True, "ellipsis"
            rows.append(row)
        return Group(main, *rows)


_package: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar("package", default=None)
"""The package the activities are for meanwhile, if any, with the width of the names of the packages: for_package()."""


@contextlib.contextmanager
def for_package(name: str, width: int) -> Generator[None]:
    """Show the activities meanwhile as those of the package `name`, in CI: after its name, padded to `width`, like the
    lines of its build, without the name at the end of their descriptions, like downloading the ccache of `name`.
    """
    token = _package.set((name, width))
    try:
        yield
    finally:
        _package.reset(token)


_board: Board | None = None
"""The board shown on the terminal, if any: the activities show their lines in it, see activity()."""


class _AboveBoard(io.StringIO):
    """The output of the results' console while a board shows, on the same terminal: printed by the messages' console,
    line by line, above the board, which a write of its own at the cursor would leave its lines behind of.
    """

    def __init__(self) -> None:
        super().__init__()
        self.pending = ""
        self.lock = threading.Lock()

    def write(self, text: str) -> int:
        with self.lock:
            *lines, self.pending = (self.pending + text).split("\n")
            for line in lines:
                messages.print(Text.from_ansi(line))
        return len(text)

    def isatty(self) -> bool:
        return True


@contextlib.contextmanager
def board(title: str, total: float, jobs: int, left: Callable[[], float] | None = None) -> Generator[Board]:
    """Show a Board of activities running at the same time, expected to last `total` seconds, by `jobs` at once, with
    the time `left` they give, if any, on a terminal: the activities started meanwhile show their lines in it, and the
    messages show above it. Elsewhere, like in CI, it shows nothing, and the activities show as usual.
    """
    global _board  # noqa: PLW0603, the one live display rich allows
    shown = Board(title, total, jobs, left)
    if not messages.is_interactive or _board:
        yield shown
        return
    above = console.is_terminal  # rather than a pipe, like that of tee
    with Live(get_renderable=shown.render, console=messages, transient=True, refresh_per_second=8):
        _board = shown
        if above:
            console.file = _AboveBoard()
        try:
            yield shown
        finally:
            _board = None
            if above:
                console.file = sys.stdout


type Transfer = Callable[[str, int], contextlib.AbstractContextManager[Callable[[int], None]]]
"""What shows the transfer of a file, of its name and size, as long as it runs: given the bytes transferred, as they
come. See transfers()."""


@contextlib.contextmanager
def transfers(title: str, total: int, jobs: int) -> Generator[Transfer]:
    """Show the transfer of files of `total` bytes, `jobs` at once, like the builds, see board(): the bytes transferred
    over the total, with their rate and the time left, then a line for each file being transferred, with its own; and
    yield what shows each, see Transfer.
    """
    lock, started, done = threading.Lock(), time.monotonic(), 0

    def rate() -> float:
        return done / max(time.monotonic() - started, 1e-3)

    with board(title, total, jobs, left=lambda: (total - done) / rate() if done else 0) as shown:

        @contextlib.contextmanager
        def transfer(name: str, size: int) -> Generator[Callable[[int], None]]:
            seen = 0
            with shown.line(name) as on_line:

                def transferred(chunk: int) -> None:
                    nonlocal seen, done
                    seen += chunk
                    on_line(f"{amount(seen)}/{amount(size)}")
                    with lock:
                        done += chunk
                        shown.done = done
                        shown.summary = f"{amount(done)}/{amount(total)}, {amount(int(rate()))}/s"

                yield transferred

        yield transfer


@dataclass
class TreeProgress:
    """The progress of the `count` files of a tree, downloaded several at once, given together to `on_line`: the files
    done, and the size downloaded, out of their `total` size, when known.
    """

    on_line: Callable[[str], None]
    count: int
    total: int | None = None
    downloaded: dict[str, int] = field(default_factory=dict)
    finished: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def report(self, name: str) -> Callable[[int, int, int], None]:
        """Return the ``urlretrieve`` report hook of the file `name`."""

        def report(blocks: int, block_size: int, total: int) -> None:
            with self.lock:
                self.downloaded[name] = min(blocks * block_size, total) if total > 0 else blocks * block_size
                self._show()

        return report

    def done(self, name: str) -> None:
        """Count the file `name` as done."""
        with self.lock:
            self.finished.add(name)
            self._show()

    def _show(self) -> None:
        size = f"{sum(self.downloaded.values()) / 2**20:.1f}"
        total = "" if self.total is None else f"/{self.total / 2**20:.1f}"
        self.on_line(f"{len(self.finished)}/{self.count} files, {size}{total} MiB")


def download_progress(on_line: Callable[[str], None], prefix: str = "") -> Callable[[int, int, int], None]:
    """Return a ``urlretrieve`` report hook giving the downloaded size to `on_line`, after `prefix`."""

    def report(blocks: int, block_size: int, total: int) -> None:
        size = blocks * block_size / 2**20
        if total > 0:
            on_line(f"{prefix}{min(size, total / 2**20):.1f}/{total / 2**20:.1f} MiB")
        else:
            on_line(f"{prefix}{size:.1f} MiB")

    return report
