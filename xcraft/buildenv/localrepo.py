"""Local repositories of RPMs, as the containers see them, and the directories xcraft makes."""

from __future__ import annotations

import shutil
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

from xcraft import process
from xcraft.buildenv import container
from xcraft.display import activity, download_progress
from xcraft.process import sha256_of
from xcraft.project import own_id

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project
    from xcraft.signing import Signer

_LEAD = 96
"""The size of the lead of an RPM, before its signature header."""
_TAGS = {1000: "name", 1001: "version", 1002: "release", 1003: "epoch", 1022: "arch", 1044: "sourcerpm"}
"""The tags of an RPM header rpm_header() reads, by number."""
_INT32 = 4
"""The type of the integers of an RPM header, like the epoch: the others it reads are strings."""

# its own id in each project, {repo}, for its own metadata in the dnf cache the containers share: the builds do
# not depend on it, nor their keys
REPO_FILE = """\
[{repo}]
name=xcraft local builds
baseurl=file:///xcraft-repo
priority=0
gpgcheck=0
metadata_expire=0
"""


class RepoError(RuntimeError):
    """Raised when a repository cannot be made."""


def repo_id(project: Project) -> str:
    """Return the id of the repository of our builds in the containers: its own in each project, see REPO_FILE."""
    return f"xcraft-{project.id}"


def link(src: Path, dest: Path) -> None:
    """Make `dest` a hard link to `src`, or a copy on another file system, replacing the file it was: never writing
    into it, which may be hard linked to the cache, like a build of another key of the same file name.
    """
    if dest.absolute() == src.absolute():
        msg = f"cannot link {src} to itself"
        raise RepoError(msg)
    dest.unlink(missing_ok=True)
    try:
        dest.hardlink_to(src)
    except OSError:
        shutil.copy2(src, dest)


OUTPUT_MARKER = ".xcraft-output"
"""Marks the directories xcraft made, which it can empty."""


def fresh_dir(project: Project, path: Path) -> None:
    """Make `path` an empty directory, refusing to empty one with content xcraft did not make.

    xcraft made the directories in .xcraft/, and those with its marker: not any repository, like a mirror given as
    --output.
    """
    ours = path.resolve().is_relative_to(project.state.resolve()) or (path / OUTPUT_MARKER).exists()
    if path.exists() and any(path.iterdir()) and not ours:
        msg = f"{path} isn't empty, and has no {OUTPUT_MARKER} marker, so it isn't emptied"
        raise RepoError(msg)
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    (path / OUTPUT_MARKER).touch()


def extra_rpms(project: Project) -> list[Path]:
    """Return the extra upstream RPMs, in their cache, by SHA-256, of the SHA-256 of their pins: downloaded when
    missing, or of other contents.
    """
    rpms = []
    for extra in project.config.extra_upstream.values():
        rpm = project.state / "cache/extra" / extra.sha256 / extra.url.rsplit("/", 1)[-1]
        if not rpm.exists() or sha256_of(rpm) != extra.sha256:
            rpm.parent.mkdir(parents=True, exist_ok=True)
            tmp = rpm.with_name(f"{rpm.name}.{own_id()}.part")  # the platforms resolve at the same time
            with activity(f"downloading {rpm.name}") as on_line:
                process.download(extra.url, tmp, download_progress(on_line))
            if (digest := sha256_of(tmp)) != extra.sha256:
                tmp.unlink()
                msg = f"{extra.url} has other contents, {digest}, than pinned in xcraft.toml, {extra.sha256}"
                raise RepoError(msg)
            tmp.replace(rpm)
        rpms.append(rpm)
    return rpms


def rpm_header(rpm: Path) -> dict[str, str]:
    """Return the name, version, release, epoch, if any, architecture and source package of the RPM `rpm`, by tag
    name, read from its header, natively.
    """
    with rpm.open("rb") as f:
        f.seek(_LEAD)
        for signature in (True, False):
            magic, count, size = struct.unpack(">4s4xII", f.read(16))
            if magic[:3] != b"\x8e\xad\xe8":
                msg = f"{rpm} is not an RPM"
                raise RepoError(msg)
            index, store = f.read(16 * count), f.read(size)
            if signature:
                f.seek(-size % 8, 1)  # the signature header is padded to 8 bytes
    return {
        _TAGS[tag]: str(struct.unpack_from(">I", store, offset)[0])
        if kind == _INT32
        else store[offset : store.index(b"\0", offset)].decode()
        for tag, kind, offset, _ in struct.iter_unpack(">IIII", index)
        if tag in _TAGS
    }


@dataclass
class LocalRepo:
    """A repository of locally built packages, as seen by the containers: the repository of our builds of the project,
    or, with a `name`, one of its own, for the build of that package, which builds at the same time as others have
    theirs.
    """

    project: Project
    path: Path
    up_to_date: bool = False
    name: str = ""

    @property
    def id(self) -> str:
        """Return its id in the containers: one of its own for a build, as they share the cache of dnf, whose
        metadata of another one, refreshed by another build, would otherwise replace its own.
        """
        return f"{repo_id(self.project)}-{self.name}" if self.name else repo_id(self.project)

    def reset(self, *, extra_upstream: bool = True) -> None:
        """Start the repository over, with only the extra upstream RPMs, or empty."""
        fresh_dir(self.project, self.path)
        self.up_to_date = False
        for rpm in extra_rpms(self.project) if extra_upstream else []:
            link(rpm, self.path / rpm.name)

    def add(self, build: Path) -> None:
        """Add the binary RPMs of a build."""
        for rpm in (build / "RPMS").rglob("*.rpm"):
            link(rpm, self.path / rpm.name)
        self.up_to_date = False

    def volumes(self) -> list[str]:
        """Return the volumes making the repository available to a container, as the xcraft repository."""
        self.index()
        repo_file = self.path.with_name(f"{self.path.name}.repo")
        repo_file.write_text(REPO_FILE.format(repo=self.id))
        return [f"{self.path}:/xcraft-repo:ro", f"{repo_file}:/etc/yum.repos.d/xcraft.repo:ro"]

    def index(self, signer: Signer | None = None) -> None:
        """Generate the metadata of the repository, when it changed, signed by `signer`, if any."""
        if not self.up_to_date:
            container.run(
                self.project.on_host(),  # natively: the metadata does not depend on the architecture
                "repo",
                "createrepo_c -q /repo",
                volumes=[f"{self.path}:/repo"],
                show=f"indexing the dependencies of {self.name}" if self.name else "indexing the local repository",
            )
            self.up_to_date = True
        if signer:
            signer.sign_file(self.path / "repodata/repomd.xml")
