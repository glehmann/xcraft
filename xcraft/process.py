"""Running commands and downloading files, logged at debug level, to follow what xcraft does: xcraft --debug shows
them; and the hashes, tails and changes of files and sets, which the commands need without the terminal.

The operations on the remote storage are logged there too, in xcraft.storage.remote.
"""

from __future__ import annotations

import hashlib
import http.client
import logging
import shlex
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

log = logging.getLogger("xcraft")


@contextmanager
def thread_pool(workers: int) -> Generator[ThreadPoolExecutor]:
    """Return a pool of `workers` threads, which waits for its tasks at the end, an error included, but on Ctrl-C: the
    tasks not started are cancelled, and those running left to the end of the process, which xcraft's main() does not
    wait for.
    """
    pool = ThreadPoolExecutor(workers)
    try:
        yield pool
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    except BaseException:
        pool.shutdown()  # like ThreadPoolExecutor: what follows, like a cleanup, may need them done
        raise
    pool.shutdown()


def run(
    cmd: list[str],
    *,
    check: bool = True,
    capture: bool = False,
    input: str | None = None,  # noqa: A002, like subprocess.run
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `cmd`, capturing its output with `capture`, and return how it went; with `check`, fail when it fails."""
    log.debug("running %s", shlex.join(cmd))
    return subprocess.run(cmd, check=check, capture_output=capture, text=True, input=input, env=env)


def run_bytes(cmd: list[str], input: bytes = b"") -> bytes:  # noqa: A002, like subprocess.run
    """Run `cmd`, failing when it fails, and return its output, as is: for streams like those of git fast-export."""
    log.debug("running %s", shlex.join(cmd))
    return subprocess.run(cmd, check=True, capture_output=True, input=input).stdout


def popen(
    cmd: list[str],
    *,
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    """Start `cmd`, with the given standard streams, for its output as it comes, or to write to it."""
    log.debug("starting %s", shlex.join(cmd))
    return subprocess.Popen(cmd, stdin=stdin, stdout=stdout, stderr=stderr, text=True, errors="replace", env=env)


def read_tail(path: Path, size: int = 2**20) -> list[str]:
    """Return the lines of the last `size` bytes of `path`, without the partial first one."""
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - size))
        lines = f.read().decode(errors="replace").splitlines()
    return lines[1:] if path.stat().st_size > size else lines


def changes(before: set[str], after: set[str]) -> list[str]:
    """Return what `after` has but not `before`, as ``+<it>``, then what it lost, as ``-<it>``."""
    return [*(f"+{e}" for e in sorted(after - before)), *(f"-{e}" for e in sorted(before - after))]


def sha256_of(path: Path) -> str:
    """Return the SHA-256 hex digest of a file."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def code_hash(root: Path) -> str:
    """Return a hash of the files of `root`, but the bytecode Python leaves there, which differs by checkout."""
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(f"{path.relative_to(root)}\0".encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


TIMEOUT = 60
"""The seconds a request waits to connect, or for more data, like those of botocore: a server stalled fails it, rather
than blocking the command, or its fallback to another server."""

_BLOCK = 1 << 16


def download(
    url: str,
    dest: Path,
    report: Callable[[int, int, int], None] | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    """Download `url` to `dest`, with the request `headers`, giving the progress to `report`, like urlretrieve, and
    raise OSError when it fails, like when the server closes the connection too soon, or stalls, see TIMEOUT.
    """
    log.debug("downloading %s to %s", url, dest)
    request = urllib.request.Request(url, headers=headers or {})  # noqa: S310, a URL of the specs or of xcraft.toml
    try:
        # urlretrieve, which has no timeout
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response, dest.open("wb") as file:  # noqa: S310
            total, size, blocks = int(response.headers.get("Content-Length", -1)), 0, 0
            if report:
                report(0, _BLOCK, total)
            while chunk := response.read(_BLOCK):
                file.write(chunk)
                size, blocks = size + len(chunk), blocks + 1
                if report:
                    report(blocks, _BLOCK, total)
    except http.client.HTTPException as e:
        msg = f"{url}: {str(e) or type(e).__name__}"
        raise OSError(msg) from e
    if size < total:  # but without a Content-Length, -1
        msg = f"{url}: retrieval incomplete: got only {size} out of {total} bytes"
        raise OSError(msg)


def git(*args: str) -> str:
    """Run git and return its stripped output."""
    return run(["git", *args], capture=True).stdout.strip()
