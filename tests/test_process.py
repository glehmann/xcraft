"""The processes and threads of xcraft: its pools of threads, and its downloads."""

from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

from xcraft import process


def should_cancel_pending_tasks_when_interrupted() -> None:
    started, release, ran = threading.Event(), threading.Event(), []

    def task(i: int) -> None:
        started.set()
        release.wait(5)
        ran.append(i)

    futures: list[Future[None]] = []

    def interrupted() -> None:
        with process.thread_pool(1) as pool:
            futures.extend(pool.submit(task, i) for i in range(3))
            started.wait(5)
            raise KeyboardInterrupt  # Ctrl-C, while the first task runs

    with pytest.raises(KeyboardInterrupt):
        interrupted()
    # the others never start, and the first one is not waited for
    assert [f.cancelled() for f in futures] == [False, True, True]
    assert not futures[0].done()
    release.set()
    futures[0].result(5)
    assert ran == [0]


def should_wait_for_all_tasks_even_on_error() -> None:
    ran = []
    with process.thread_pool(2) as pool:
        for i in range(4):
            pool.submit(ran.append, i)
    assert sorted(ran) == [0, 1, 2, 3]
    # on an error too, all of them: what follows, like a cleanup, may need them done
    ran.clear()
    with pytest.raises(ValueError, match="failed"), process.thread_pool(2) as pool:  # noqa: PT012, raised in the pool
        for i in range(4):
            pool.submit(lambda i: (time.sleep(0.1), ran.append(i)), i)
        raise ValueError("failed")  # noqa: EM101, a test
    assert sorted(ran) == [0, 1, 2, 3]


def should_fail_a_download_from_a_server_which_stalls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process, "TIMEOUT", 0.5)
    # which takes the connection, by its backlog, but never answers
    with socket.create_server(("127.0.0.1", 0)) as server, pytest.raises(OSError, match="timed out"):
        process.download(f"http://127.0.0.1:{server.getsockname()[1]}/file", tmp_path / "file")
