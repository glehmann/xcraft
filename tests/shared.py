"""What the tests resolve, and what their containers make, shared by the tests and kept for the next sessions: see
resolutions(), containers() and keys(); run as a module, xcraft with them, on the builder of the tests, see conftest.py.
"""

from __future__ import annotations

import fcntl
import functools
import gzip
import hashlib
import io
import itertools
import json
import os
import re
import struct
import subprocess
import tarfile
import time
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests import TOYS
from xcraft.__main__ import main
from xcraft.buildenv import container as podman
from xcraft.buildenv import resolution, upstream_copy
from xcraft.buildenv.container import repo_file
from xcraft.buildenv.localrepo import extra_rpms
from xcraft.buildenv.resolution import Resolved
from xcraft.process import sha256_of
from xcraft.project import Project, own_id
from xcraft.signing import Signer

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

_STEPS = ("lint", "payloads", "repo", "repodata", "republish", "sign", "signatures", "specs")
"""The steps shared, with the builds, whose containers have the names of their projects: those which only depend on what
they are given, that many tests give the same."""
_SIGNED = ("repo", "repodata", "sign")
"""Those whose results depend on the signatures of the RPMs."""
_ID = re.compile(r"xcraft-[0-9a-f]{8}(?![0-9a-f])")
"""The id of a project, of its path, in what its containers get, and tell."""
_UNUSED = (
    "installable.py",
    "iso.py",
    "packages.py",
    "pin.py",
    "request.py",
    "requires.py",
    "same.py",
    *(f.name for f in resolution.RESOLVER),
)
"""The scripts of the build environment neither the builds nor these steps run."""
_VOLUME_STATE = ("/ccache", "/dune-cache")
"""The caches of the builds, which are shared without any only: those using them are the tests of the caches."""


def unsigned(data: bytes) -> bytes:
    """Return the RPM `data` without its signatures, which differ with the keys of the tests: after its lead, of 96
    bytes, and its signature header, of 16 bytes, its index and its store, padded to 8 bytes.
    """
    if not data.startswith(b"\xed\xab\xee\xdb"):
        return data
    entries, size = struct.unpack(">II", data[104:112])
    end = 96 + 16 + 16 * entries + size
    return data[end + -end % 8 :]


def unsigned_sha256(path: Path) -> str:
    """Return the SHA-256 of the file `path`, without its signatures when it is an RPM."""
    return hashlib.sha256(unsigned(path.read_bytes())).hexdigest()


def _files(directory: Path, ignored: Callable[[Path], bool]) -> Iterator[Path]:
    """Return the files and links in `directory`, but those `ignored`, with what is in them."""
    for path in sorted(directory.iterdir()):
        if ignored(path) or path.name == "__pycache__":
            continue
        if path.is_dir() and not path.is_symlink():
            yield from _files(path, ignored)
        else:
            yield path


def _hash(source: Path, *, signed: bool, ignored: Callable[[Path], bool]) -> list[list[str]]:
    """Return the files of the `source` of a volume, with their modes and contents, the signatures too if `signed`."""

    def entry(path: Path) -> list[str]:
        if path.is_symlink():
            return [path.relative_to(source).as_posix(), "link", str(path.readlink())]
        data = path.read_bytes()
        if path.suffix == ".repo":
            data = _ID.sub("xcraft-id", data.decode()).encode()
        digest = hashlib.sha256(data if signed else unsigned(data)).hexdigest()
        return [path.relative_to(source).as_posix(), f"{path.stat().st_mode:o}", digest]

    if not source.is_dir():
        return [["", *entry(source)[1:]]]
    return [entry(path) for path in _files(source, ignored)]


def _metadata(repodata: Path) -> list[list[str]]:
    """Return what dnf reads of the metadata `repodata` of a local repository, the files repomd.xml names, by their
    types, but the checksums, sizes, times and header ranges, which the signatures of its RPMs change.
    """
    if not (repomd := repodata / "repomd.xml").exists():
        return []
    entries: list[list[str]] = []
    for kind, href in re.findall(r'<data type="(\w+)">.*?<location href="([^"]+)"', repomd.read_text(), re.DOTALL):
        if not (path := repodata.parent / href).exists():
            entries.append([kind, ""])
            continue
        data = path.read_bytes()
        if path.suffix == ".zst":  # which Python reads from 3.14 only
            data = subprocess.run(["zstd", "-dcq"], input=data, capture_output=True, check=True).stdout
        elif path.suffix == ".gz":
            data = gzip.decompress(data)
        data = re.sub(rb'[0-9a-f]{64}|\b(?:file|package|start|end)="\d+"', b"", data)
        entries.append([kind, hashlib.sha256(data).hexdigest()])
    return entries


def _volume(step: str, source: str, dest: str, work: Path | None) -> object:
    """Return what the volume `source` gives the container of `step` on `dest`, the same for the same."""
    path = Path(source)
    if dest in ("/var/cache/dnf", "/pinned"):  # a volume, and the repository its pins name
        return path.name if dest == "/pinned" else ""
    if dest == "/checked":
        assert work
        # those checked, of all those of the store, whose directories are their SHA-256, as checked
        store = re.compile(r"/[0-9a-f]{64}/")
        files = [line.removeprefix("/checked/") for line in (work / "packages").read_text().splitlines()]
        return [
            [f, "" if store.search(f"/{f}") else hashlib.sha256((path / f).read_bytes()).hexdigest()] for f in files
        ]
    if dest == "/project":
        return _hash(path, signed=True, ignored=lambda p: p.parent == path and p.name.startswith((".", "xcraft.")))
    if dest == "/xcraft-repo":
        return [_hash(path, signed=False, ignored=lambda p: p.name == "repodata"), _metadata(path / "repodata")]
    if dest == "/gpg-agent":  # a socket: its key is in /work
        return ""
    # gnupg is the keyring reading the fingerprints of the keys, which gpg dates
    unused = {"/xcraft": _UNUSED, "/work": ("gnupg",)}.get(dest, ())
    return _hash(path, signed=step in _SIGNED, ignored=lambda p: p.name in unused)


def _parsed(cmd: list[str]) -> tuple[str, dict[str, tuple[str, str]]] | None:
    """Return the step of the podman command `cmd`, build for the builds, and its volumes, with their options, by their
    paths in the container, or None when it is not of those shared.
    """
    if cmd[:2] != ["podman", "run"] or "--name" not in cmd:
        return None
    name = cmd[cmd.index("--name") + 1]
    if re.match(r"xcraft-[0-9a-f]{8}-", name):
        step = "build"
    elif (match := re.fullmatch(r"xcraft-([a-z]+)-\d+-\d+", name)) and match[1] in _STEPS:
        step = str(match[1])
    else:
        return None
    volumes = {}
    for arg, value in itertools.pairwise(cmd):
        if arg == "--volume":
            source, dest, *options = value.split(":")
            volumes[dest] = (source, ",".join(options))
    if any(dest in volumes and any(Path(volumes[dest][0]).iterdir()) for dest in _VOLUME_STATE):
        return None
    # a package linked to its source tree, whose BUILD/ is kept
    if step == "build" and any((Path(volumes["/build"][0]) / d).exists() for d in ("BUILD", "RPMS")):
        return None
    return step, volumes


def _key(cmd: list[str], step: str, volumes: dict[str, tuple[str, str]]) -> str:
    """Return the key of what the podman command `cmd` of `step` makes, with its `volumes`: what it is given."""
    args = list(cmd)
    del args[args.index("--name") : args.index("--name") + 2]
    args = [a for a, before in zip(args, ["", *args], strict=False) if "--volume" not in (a, before)]
    work = Path(volumes["/work"][0]) if "/work" in volumes else None
    given = {d: [options, _volume(step, source, d, work)] for d, (source, options) in sorted(volumes.items())}
    return hashlib.sha256(json.dumps([[_ID.sub("xcraft-id", a) for a in args], given]).encode()).hexdigest()


def _states(volumes: dict[str, tuple[str, str]]) -> dict[str, dict[str, tuple[int, int]]]:
    """Return the state of each file of the volumes the container may write, by their paths."""
    return {
        dest: {
            p.relative_to(source).as_posix(): (p.lstat().st_mtime_ns, p.lstat().st_ino)
            for p in _files(Path(source), lambda p: p.name in ("BUILD", "BUILDROOT"))
        }
        for dest, (source, options) in volumes.items()
        if "ro" not in options.split(",") and Path(source).is_absolute() and Path(source).is_dir()
    }


def _record(
    entry: Path,
    volumes: dict[str, tuple[str, str]],
    before: dict[str, dict[str, tuple[int, int]]],
    log: Path,
    ident: str,
) -> None:
    """Keep in `entry` what a container made: its log, of the project `ident`, and the files of its volumes it wrote,
    and removed, since `before`.
    """
    after = _states(volumes)
    if any(after.get(dest) for dest in _VOLUME_STATE):
        return
    text = log.read_bytes().replace(ident.encode(), b"xcraft-id")
    removed = {dest: sorted(before[dest].keys() - files.keys()) for dest, files in after.items()}
    with tarfile.open(part := entry.with_name(f".{entry.name}-{os.getpid()}"), "w:gz", compresslevel=1) as tar:
        for name, data in (("log", text), ("removed.json", json.dumps(removed).encode())):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        for dest, files in after.items():
            for name, state in files.items():
                if before[dest].get(name) != state:
                    tar.add(Path(volumes[dest][0]) / name, f"{dest}/{name}")
    part.rename(entry)


def _replay(
    entry: Path, volumes: dict[str, tuple[str, str]], log: Path, ident: str, on_line: Callable[[str], None] | None
) -> None:
    """Make again what `entry` kept of a container, in its `volumes` and `log`, for the project `ident`."""
    os.utime(entry)  # used, see build_environment()

    def content(tar: tarfile.TarFile, name: str) -> bytes:
        file = tar.extractfile(name)
        assert file
        return file.read()

    with tarfile.open(entry) as tar:
        text = content(tar, "log").replace(b"xcraft-id", ident.encode())
        removed = json.loads(content(tar, "removed.json"))
        for dest, names in removed.items():
            for name in names:
                (Path(volumes[dest][0]) / name).unlink()
            for member in tar:
                if member.name.startswith(f"{dest[1:]}/"):
                    name = member.name.removeprefix(f"{dest[1:]}/")
                    tar.extract(member.replace(name=name, mtime=time.time()), volumes[dest][0], filter="tar")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(text)
    if on_line:
        for line in text.decode(errors="replace").splitlines(keepends=True):
            on_line(line)


def containers(kept: Path) -> Callable[..., int]:
    """Return container._run_logged(), running once, for all the workers and the next sessions, which `kept` is of, the
    builds and the steps _STEPS given the same: the command, the image, the scripts, and the files of the volumes, but
    the signatures of the RPMs the builds use. Not those failing, nor with the caches of the compilers. The original is
    its __wrapped__, see the real_containers fixture, for the tests of what their containers do each time.
    """
    run = podman._run_logged

    @functools.wraps(run)
    def run_logged(cmd: list[str], log: Path, on_line: Callable[[str], None] | None, container: str | None) -> int:
        if not (parsed := _parsed(cmd)):
            return run(cmd, log, on_line, container)
        step, volumes = parsed
        entry = kept / step / f"{_key(cmd, step, volumes)}.tar.gz"
        ident = match[0] if (match := _ID.search(" ".join(cmd))) else "xcraft-id"
        entry.parent.mkdir(parents=True, exist_ok=True)
        with (entry.parent / f".{entry.name}.lock").open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # by the first of the workers
            if not entry.exists():
                before = _states(volumes)
                if not (status := run(cmd, log, on_line, container)):
                    _record(entry, volumes, before, log, ident)
                return status
        _replay(entry, volumes, log, ident, on_line)
        return 0

    return run_logged


def resolutions(kept: Path) -> Callable[..., Resolved]:
    """Return resolution._run(), resolving once, for all the workers and the next sessions, which `kept` is of, what the
    tests resolve the same, by what it is resolved from: the built RPMs too, by their contents but their signatures,
    the metadata of the local repositories, wherever they are, and what the lock pins and records. Not those of packages
    published again from the toys, which depend on the rest of the lock. The original is its __wrapped__, for the tests
    of the resolutions.
    """
    run = resolution._run

    @functools.wraps(run)
    def shared(
        project: Project, data: dict[str, object], *, show: str, rpms: Sequence[Path] = (), quiet: bool = False
    ) -> Resolved:
        local = [Path(volume.split(":")[0]) for volume in podman.local_repos(project)]
        repos = repo_file(project)
        for i, path in enumerate(local):
            repos = repos.replace(f"file://{path}/", f"file://{i}/")
        metadata = [path / "repodata/repomd.xml" for path in local]
        inputs = [
            *(f.read_text() for f in resolution.RESOLVER), repos, upstream_copy.repo_file(project), project.arch,
            project.config.base_image, data,
            sorted([*(unsigned_sha256(f) for f in rpms), *(sha256_of(f) for f in extra_rpms(project))]),
            [sha256_of(f) if f.exists() else "" for f in metadata],
            resolution._contents(project), resolution._recorded(project),
        ]  # fmt: skip
        path = kept / f"{hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()}.json.gz"
        if path.exists():
            os.utime(path)  # used, see build_environment()
            return Resolved.model_validate_json(gzip.decompress(path.read_bytes()))
        resolved = run(project, data, show=show, rpms=rpms, quiet=quiet)
        if not resolved.republished or not all(path.is_relative_to(TOYS) for path in local):
            path.parent.mkdir(parents=True, exist_ok=True)
            (part := path.with_name(f".{path.name}-{own_id()}")).write_bytes(
                gzip.compress(resolved.model_dump_json().encode(), compresslevel=1)
            )
            part.rename(path)
        return resolved

    return shared


generated: Counter[tuple[str, ...]] = Counter()
"""How many keys a test generated, by the arguments of gpg."""


def keys(kept: Path, owner: str = "") -> Callable[..., str]:
    """Return Signer.gpg(), generating the same keys for all the tests, workers and sessions, which `kept` is of: the
    first key of each test is the same, the second too, but another one. What the containers make from packages signed
    by them is then shared too. The keys of another `owner`, like the builder, are others.
    """
    run = Signer.gpg

    @functools.wraps(run)
    def gpg(self: Signer, *args: str) -> str:
        if "--quick-generate-key" not in args:
            return run(self, *args)
        generated[args] += 1
        path = kept / f"{hashlib.sha256(json.dumps([owner, generated[args], args]).encode()).hexdigest()}.asc"
        path.parent.mkdir(parents=True, exist_ok=True)
        with (path.parent / ".lock").open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            if path.exists():
                os.utime(path)  # used, see build_environment()
                return run(self, "--import", str(path))
            output = run(self, *args)
            (part := path.with_suffix(".part")).write_text(run(self, "--armor", "--export-secret-keys"))
            part.rename(path)
            return output

    return gpg


if __name__ == "__main__":  # xcraft, on the builder of the tests
    kept_ = Path(os.environ["XCRAFT_TEST_SHARED"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(resolution, "_run", resolutions(kept_))
        patch.setattr(podman, "_run_logged", containers(kept_ / "containers"))
        patch.setattr(Signer, "gpg", keys(kept_ / "keys", "builder"))
        main()
