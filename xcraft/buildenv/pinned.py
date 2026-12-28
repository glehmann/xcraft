"""Share pinned RPMs by SHA-256 in a host podman volume. Prefer a complete remote copy, falling back to upstream.
Check each architecture's repository before mounting it read-only at /pinned. The base image digest already pins
its installed packages, so they need no reinstall.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import math
import os
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

from xcraft import process
from xcraft.buildenv.lock import cached_lock
from xcraft.display import activity
from xcraft.process import freed_by, log, sha256_of, thread_pool

if TYPE_CHECKING:
    from collections.abc import Iterable

    from xcraft.buildenv.lock import Pin
    from xcraft.project import Project, Remote

VOLUME = "xcraft-pinned"
"""The podman volume of the store of the pinned RPMs, and of their repositories."""
REPO_ID = "xcraft-pinned"
URL = "file:///pinned"
REPO_FILE = f"[{REPO_ID}]\nname={REPO_ID}\nbaseurl={URL}\ngpgcheck=0\nmetadata_expire=0\n"
"""The definition of the only upstream repository of the image: its metadata is read again each time, as /pinned may
have other pins then."""


class PinnedError(RuntimeError):
    """Raised when the pinned packages are not in the lock, or cannot be downloaded."""


def pins(project: Project) -> dict[str, Pin]:
    """Return the pinned binary packages of the architecture of `project`, of its lock."""
    if not (pinned := cached_lock(project).binaries.get(project.arch)):
        msg = (
            f"No binary packages are pinned for {project.arch} in xcraft.lock. Run xcraft build --ids, which pins them."
        )
        raise PinnedError(msg)
    return dict(pinned)  # of the lock shared by the callers


_checked: set[tuple[Path, frozenset[str]]] = set()
"""The repositories whose RPMs this process checked."""


def forget() -> None:
    """Forget the repositories checked, for a new command, which checks them again."""
    _checked.clear()


def _intact(path: Path, pin: Pin) -> bool:
    return path.exists() and sha256_of(path) == pin.sha256


def file_name(name: str, pin: Pin) -> str:
    """Return the file name of the RPM of the pinned package `name`, as pin.py names it."""
    return f"{name}-{pin.evr.split(':')[-1]}.{pin.arch}.rpm"


@functools.cache
def volume(name: str) -> Path:
    """Return the directory of the podman volume `name`, made if needed, once by process."""
    # Another thread or command may make it at the same time: --ignore then fails with "volume already exists", as
    # podman checks that it exists before making it. The inspection fails when it is really missing.
    process.run(["podman", "volume", "create", "--ignore", name], capture=True, check=False)
    inspect = ["podman", "volume", "inspect", "--format", "{{.Mountpoint}}", name]
    return Path(process.run(inspect, capture=True).stdout.strip())


def _store() -> Path:
    return volume(VOLUME)


def _from_copies(project: Project, pinned: dict[str, Pin], directory: Path) -> bool:
    """Make in `directory` the repository of the `pinned` packages from a copy of the remote storages, and return
    whether one has them all: the RPMs the store misses downloaded and checked against their pins, without a container.
    A copy failing is skipped. Its metadata is only as trusted as the copy: the image and the builds check what they
    installed against the pins.
    """
    from xcraft.buildenv import repodata, upstream_copy  # noqa: PLC0415, which import it, through xcraft.buildenv.container
    from xcraft.storage import remote  # noqa: PLC0415

    store = _store() / "rpms"
    for storage in remote.storages(project):
        try:
            with tempfile.TemporaryDirectory(prefix="xcraft-copy-") as tmp:
                entries = upstream_copy.read(storage, project.arch, Path(tmp))[0]
            if any(pin.sha256 not in entries for pin in pinned.values()):
                continue

            def fetch(item: tuple[str, Pin], storage: Remote = storage) -> bool:
                name, pin = item
                rpm = store / pin.sha256 / file_name(name, pin)
                rpm.parent.mkdir(parents=True, exist_ok=True)
                part = rpm.with_name(f".{rpm.name}.{os.getpid()}")
                path = f"{upstream_copy.PREFIX}/{project.arch}/{file_name(name, pin)}"
                if not remote.download(storage, path, part) or sha256_of(part) != pin.sha256:
                    part.unlink(missing_ok=True)
                    return False
                part.chmod(0o444)
                part.rename(rpm)
                return True

            missing = [(n, p) for n, p in pinned.items() if not (store / p.sha256 / file_name(n, p)).exists()]
            with activity(f"getting the pinned packages of {project.arch}"), thread_pool(remote.MANY) as pool:
                if not all(pool.map(fetch, missing)):
                    continue
        except (remote.RemoteError, upstream_copy.UpstreamError, OSError) as e:
            log.warning("not getting the pinned packages from %s: %s", storage.url, e)
            continue
        directory.mkdir(parents=True)
        for name, pin in pinned.items():
            os.link(store / pin.sha256 / file_name(name, pin), directory / file_name(name, pin))
        repodata.write(directory, {file_name(n, p): entries[p.sha256] for n, p in pinned.items()})
        return True
    return False


def download(project: Project, pinned: dict[str, Pin], *directory: str) -> None:
    """Download into the store the `pinned` packages it misses, or has damaged, that the repositories still have. With
    a `directory` of the store, make it of all of them, only downloading those missing, or fail: see pin.py.
    """
    from xcraft.buildenv.container import run_natively  # noqa: PLC0415, which builds the image of the pins

    with project.tmp_dir("pin") as work:
        data = {"arch": project.arch, "pins": {name: pin.model_dump() for name, pin in pinned.items()}}
        (work / "pins.json").write_text(json.dumps(data))
        run_natively(
            project,
            "pin",
            ["python3", "/xcraft/pin.py", "/work/pins.json", *directory],
            volumes=[f"{work}:/work:ro", f"{VOLUME}:/store"],
            show=f"getting the pinned packages of {project.arch}",
        )


def _make_repository(project: Project, pinned: dict[str, Pin], store: Path, ident: str) -> None:
    """Make the repository `ident` of the `pinned` packages, of their RPMs downloaded and checked."""
    from xcraft.buildenv.container import run_natively  # noqa: PLC0415, which builds the image of the pins

    part = f"repos/.{ident}.{os.getpid()}"
    if not _from_copies(project, pinned, store / part):
        download(project, pinned, part)
        # with the tool of the host, in this container only
        run_natively(
            project.on_host(),
            "pinned-repo",
            ["bash", "-c", f"dnf -q -y install createrepo_c && createrepo_c -q /store/{part}"],
            volumes=[f"{VOLUME}:/store"],
            show=f"making the repository of the pinned packages of {project.arch}",
        )
    try:
        (store / part).rename(store / "repos" / ident)
    except OSError:
        if not (store / "repos" / ident / "repodata/repomd.xml").exists():
            raise
        shutil.rmtree(store / part)  # made meanwhile, by another command


def ident(pinned: dict[str, Pin]) -> str:
    """Return the name of the repository of the `pinned` packages in the store."""
    return hashlib.sha256(json.dumps({n: p.text() for n, p in sorted(pinned.items())}).encode()).hexdigest()


def repository(project: Project, pinned: dict[str, Pin] | None = None, unchecked: Iterable[str] | None = None) -> Path:
    """Return the repository of the `pinned` packages, by default all those of the lock, made if needed. Its RPMs are
    checked against their pins, and their signatures too, but those of the packages `unchecked`, by default those the
    lock lists as unsigned. The RPMs missing or of other contents are downloaded again, and the repository made again,
    one command at a time. The repositories share the RPMs.
    """
    skipped = unsigned(project) if unchecked is None else set(unchecked)
    pinned = pins(project) if pinned is None else pinned
    store = _store()
    repo = store / "repos" / ident(pinned)
    checked = (repo, frozenset(skipped & pinned.keys()))  # checked with as many signatures, not fewer
    if checked in _checked:
        return repo
    with (store / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # of the projects of the machine, which share it
        for _ in (1, 2):
            if not (repo / "repodata/repomd.xml").exists():
                _make_repository(project, pinned, store, repo.name)
            if not (damaged := {n: p for n, p in pinned.items() if not _intact(repo / file_name(n, p), p)}):
                os.utime(repo)  # used, see other_repositories()
                break
            for name, pin in damaged.items():  # in the store, which the repository has them hard-linked from
                (store / "rpms" / pin.sha256 / file_name(name, pin)).unlink(missing_ok=True)
            shutil.rmtree(repo)
        else:
            msg = (
                f"{', '.join(sorted(damaged))} of {project.arch} are still missing, or don't have the SHA-256 of their "
                f"pins, once downloaded again in the store {store}, so their repository can't be used"
            )
            raise PinnedError(msg)
    check_signed(project, pinned, checked[1])
    _checked.add(checked)
    return repo


def unsigned(project: Project) -> set[str]:
    """Return the pinned binary packages of the repositories of gpgcheck = false, whose signatures are unchecked."""
    return set(cached_lock(project).unsigned.get(project.arch, []))


def check_signed(project: Project, pinned: dict[str, Pin], skipped: Iterable[str] | None = None) -> None:
    """Check the RPMs of the `pinned` packages are signed with the keys of the repositories, but those `skipped`: the
    lock does not tell which repository each one is from, and their SHA-256 may come from metadata no key signs, like
    that of the upstream copies.
    """
    from xcraft.buildenv.rpmsign import check_signatures  # noqa: PLC0415, which runs containers

    skipped = unsigned(project) if skipped is None else set(skipped)
    files = {f"{p.sha256}/{file_name(n, p)}": p.sha256 for n, p in pinned.items() if n not in skipped}
    check_signatures(project, _store() / "rpms", sorted(files), what="pinned packages", digests=files)


def other_repositories(kept: set[str], used_since: float = math.inf) -> list[str]:
    """Return the repositories of the store but those of `kept` and those used since `used_since`, with those
    interrupted commands left, .<ident>.<pid>.
    """
    repos = (_store() / "repos").glob("*")
    return [repo.name for repo in repos if repo.name not in kept and repo.stat().st_mtime < used_since]


def _removal(store: Path, names: list[str], used_since: float) -> dict[str, list[Path]]:
    """Return the repositories `names` of the store unused since `used_since`, with the RPMs they leave to no
    repository, and the pinned packages of none already, like the parts of interrupted downloads, but those downloaded
    since.
    """
    repos = [r for name in names if (r := store / "repos" / name).exists() and r.stat().st_mtime < used_since]
    links = Counter(f.stat().st_ino for repo in repos for f in repo.rglob("*") if f.is_file())
    removal: dict[str, list[Path]] = {"pinned repositories": repos, "pinned packages": []}
    for rpm in (store / "rpms").glob("*/*"):
        if (stat := rpm.stat()).st_nlink == 1 + links[stat.st_ino] and stat.st_mtime < used_since:
            removal["pinned repositories" if links[stat.st_ino] else "pinned packages"].append(rpm)
    return removal


def repositories_removal(names: list[str], used_since: float = math.inf) -> dict[str, list[Path]]:
    """Return what removing the repositories `names` would remove, see remove_repositories(), as of now."""
    return _removal(_store(), names, used_since)


def remove_repositories(names: list[str], used_since: float = math.inf) -> tuple[dict[str, list[Path]], dict[str, int]]:
    """Remove the repositories `names` of the store unused since `used_since`, even by another command meanwhile, then
    the RPMs left to no repository, but those downloaded since, and return what was removed, see _removal(), and how
    many bytes that freed, by what it is.
    """
    store = _store()
    with (store / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        removal = _removal(store, names, used_since)
        sizes, _ = freed_by(removal)
        for path in (p for paths in removal.values() for p in paths):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
                with contextlib.suppress(OSError):  # of other RPMs
                    path.parent.rmdir()
    return removal, sizes


def pinned_rpm(name: str, pin: Pin) -> Path | None:
    """Return the RPM of the pinned package `name` in the store, if it has it."""
    return path if _intact(path := _store() / "rpms" / pin.sha256 / file_name(name, pin), pin) else None
