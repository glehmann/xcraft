"""xcraft verify."""

from __future__ import annotations

import contextlib
import re
import threading
import time
from collections.abc import Callable, Generator
from typing import Annotated

import typer
from rich.markup import escape

from xcraft.commands import remote_storage, unprepared_project
from xcraft.display import activity, amount, board, console
from xcraft.distribution import verify as verifier
from xcraft.project import Remote, StorageName


def verify(
    paths: Annotated[
        list[str] | None,
        typer.Argument(
            help="Only check what is under these paths of the remote storage, like .xcraft/isos/aarch64/. "
            "Needs --remote.",
            metavar="PATH",
            show_default=False,
        ),
    ] = None,
    remote: Annotated[
        StorageName | None,
        typer.Option(
            "--remote",
            metavar="NAME",
            help="Check this remote storage, named as in xcraft.toml, instead of the local caches.",
        ),
    ] = None,
    published: Annotated[
        bool,
        typer.Option(
            "--published",
            help="Also check the published repositories and ISOs, under repos/ and isos/. They are mostly copies of "
            "what is checked anyway, so this mainly finds broken files that only a publication writes, like the "
            "repository metadata. Slow: everything published is downloaded.",
        ),
    ] = False,
    fix: Annotated[
        bool,
        typer.Option(
            "--fix",
            help="Repair what is broken. In a remote storage: upload the file again from the local caches if they "
            "have an identical copy, which also repairs its published copies; otherwise delete it, so that the next "
            "push uploads it again. In the local caches: delete it, so that it is built or downloaded again.",
        ),
    ] = False,
) -> None:
    """Check that the files xcraft stored are intact: the local caches, or a remote storage with --remote.

    In a remote storage, every source archive, build, ISO and other file xcraft uploaded is downloaded and compared
    with the checksum recorded for it: in the name of a source archive, or in the signed manifest of the directory of
    the other files. This finds the files the storage lost or altered, like after its disk filled up. Listing the
    storage needs its credentials, see xcraft login.

    In the local caches, the source archives, the ISOs and the RPMs of the builds are checked the same way.

    It fails when something is broken, unless --fix repairs it.
    """
    project = unprepared_project()
    if paths and remote is None:
        msg = "the paths are those of a remote storage: give it with --remote"
        raise typer.BadParameter(msg)
    if remote is None:
        with activity("checking the caches"):
            problems = verifier.cache_problems(project)
        storage = None
    else:
        storage = remote_storage(project, remote, write=fix)
        with activity(f"reading the manifests of {remote}") as on_line:
            under = [p if p.endswith("/") else f"{p}/" for p in paths or []]
            planned = verifier.plan(project, storage, published=published, under=under, on_line=on_line)
        problems = _checked(storage, planned, f"Checking {len(planned.expected)} files of {remote}")
    for problem in problems:
        console.print(f"[red]✗[/] {escape(problem.path)}: {escape(problem.why)}")
    if not problems:
        console.print("[bold green]✓[/] nothing broken")
        return
    if not fix:
        console.print(f"{len(problems)} broken: --fix repairs them")
        raise typer.Exit(1)
    if storage is None:
        console.print(f"[bold green]✓[/] deleted {len(verifier.repair_caches(problems))}, to build or download again")
        return
    with activity("repairing"):
        sent, removed = verifier.repair(project, storage, problems)
    for path in sent:
        console.print(f"[green]↑[/] {escape(path)} uploaded again from the caches")
    for path in removed:
        console.print(f"[yellow]-[/] {escape(path)} deleted, for the next push to upload it again")
    if left := len(problems) - len(sent) - len(removed):
        console.print(f"{left} not repaired: not signed by a trusted key, or published, to delete or publish again")
        raise typer.Exit(1)


def _short(path: str) -> str:
    """Return `path` with its SHA-256, like those of the trees and of their generations, shortened, for its line."""
    return re.sub(r"[0-9a-f]{64}", lambda m: m[0][:12], path)


def _checked(storage: Remote, planned: verifier.Plan, title: str) -> list[verifier.Problem]:
    """Return what is broken of what was `planned` in `storage`, shown like the builds, see display.board(): the bytes
    downloaded over their total, with their rate and the time left, then a line for each file being downloaded.
    """
    lock, started, total, done = threading.Lock(), time.monotonic(), planned.size, 0

    def rate() -> float:
        return done / max(time.monotonic() - started, 1e-3)

    with board(title, total, verifier.READS, left=lambda: (total - done) / rate() if done else 0) as shown:

        @contextlib.contextmanager
        def file(path: str, size: int) -> Generator[Callable[[int], None]]:
            seen = 0
            with shown.line(_short(path)) as on_line:

                def read(chunk: int) -> None:
                    nonlocal seen, done
                    seen += chunk
                    on_line(f"{amount(seen)}/{amount(size)}")
                    with lock:
                        done += chunk
                        shown.done = done
                        shown.summary = f"{amount(done)}/{amount(total)}, {amount(int(rate()))}/s"

                yield read

        return verifier.remote_problems(storage, planned, file)
