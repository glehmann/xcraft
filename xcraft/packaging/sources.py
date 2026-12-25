"""Map <sha256> <filename> manifest entries to <sha256>/<filename> in the source cache.
Fetch missing archives from remote storage, falling back to the spec's URLs.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, Field, ValidationError, field_validator

from xcraft import process
from xcraft.display import activity, console, download_progress, warn
from xcraft.process import sha256_of
from xcraft.project import INTERNAL, write_atomically
from xcraft.storage import pages, remote

if TYPE_CHECKING:
    from collections.abc import Iterable

    from xcraft.project import Project, Remote


class SourceError(RuntimeError):
    """Raised when an archive cannot be downloaded, or does not match its manifest."""


class SourceManifest(BaseModel):
    """The archives of a sources manifest, by file name, with their SHA-256."""

    files: dict[
        Annotated[str, Field(pattern=r"^[^/\s](?:[^/]*[^/\s])?$")], Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    ]

    @field_validator("files")
    @classmethod
    def _names(cls, files: dict[str, str]) -> dict[str, str]:
        if bad := [name for name in files if name in (".", "..") or not name.isprintable()]:
            msg = f"invalid file name: {bad[0]!r}"
            raise ValueError(msg)
        if remote.INDEX in files:  # the page of its directory in the storage, which would replace it
            msg = f"reserved file name: {remote.INDEX!r}"
            raise ValueError(msg)
        return files


def parse_manifest(text: str) -> dict[str, str]:
    """Return the archives of the text of a sources manifest, or raise SourceError for a line that is not a SHA-256 and
    a file name, or names a file twice.
    """
    lines = [[*line.split(maxsplit=1), ""][:2] for line in text.splitlines() if line.strip()]
    if len(files := {name.rstrip(): digest for digest, name in lines}) != len(lines):
        names = [name.rstrip() for _, name in lines]
        msg = f"listed twice in the sources manifest: {', '.join(sorted({n for n in names if names.count(n) > 1}))}"
        raise SourceError(msg)
    try:
        return SourceManifest(files=files).files
    except ValidationError as e:
        msg = f"invalid sources manifest: {e.errors()[0]['msg']}: {e.errors()[0].get('input')!r}"
        raise SourceError(msg) from None


def read_manifest(path: Path) -> dict[str, str]:
    """Return the filename to SHA-256 mapping of a ``sources`` manifest."""
    return parse_manifest(path.read_text())


def manifest_text(entries: dict[str, str]) -> str:
    """Return the text of a ``sources`` manifest from a filename to SHA-256 mapping."""
    return "".join(f"{digest}  {name}\n" for name, digest in sorted(entries.items()))


def write_manifest(path: Path, entries: dict[str, str]) -> None:
    """Write a ``sources`` manifest from a filename to SHA-256 mapping."""
    write_atomically(path, manifest_text(entries))


def cache_source(cache_dir: Path, path: Path, name: str = "") -> str:
    """Store the archive at `path` in the source cache, as `name` if given, and return its SHA-256."""
    digest = sha256_of(path)
    dest = cache_dir / digest / (name or path.name)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        # next to it, then renamed: an interrupted copy would never be made again
        part = dest.with_name(f".{dest.name}.{os.getpid()}.part")
        shutil.copy2(path, part)
        part.rename(dest)
    return digest


def archive_name(url: str) -> str:
    """Return the file name of the archive at `url`: after its #/, like rpm, or the last part of its path."""
    return url.rsplit("#/", maxsplit=1)[-1] if "#/" in url else urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]


def source_path(filename: str, digest: str) -> str:
    """Return the path of a source archive in the remote storage."""
    return f"{INTERNAL}/sources/{digest}/{filename}"


def refetchable_sources(project: Project, directories: list[Path]) -> list[Path]:
    """Return those of the `directories` of the source cache, named by a SHA-256, whose archives the remote storages
    all have, at the paths the builds fetch them from: they can be removed and fetched again. Not those with other
    files, like a .part one, nor those that no storage could tell about, like offline.
    """
    wanted = {
        d: [source_path(f.name, d.name) for f in files]
        for d in directories
        if (files := list(d.iterdir())) and all(f.is_file() and not f.name.startswith(".") for f in files)
    }
    missing = {path for paths in wanted.values() for path in paths}
    for storage in remote.storages(project) if missing else []:  # in the order of the fetches
        asked = sorted(missing)
        # by batches, which keep what the storage told before it failed
        for batch in (asked[i : i + remote.REQUESTS] for i in range(0, len(asked), remote.REQUESTS)):
            try:
                missing -= remote.existing(storage, batch)
            except remote.RemoteError as e:
                warn(f"{e}, so the source archives that only {storage.url} may have are kept")
                break
    return [d for d, paths in wanted.items() if missing.isdisjoint(paths)]


def package_archives(project: Project, names: Iterable[str]) -> list[tuple[str, str]]:
    """Return the file names and SHA-256 of the archives of the ``sources`` manifests of the packages `names`."""
    return [
        (filename, digest)
        for name in names
        if (manifest := project.package_dirs[name] / "sources").exists()
        for filename, digest in sorted(read_manifest(manifest).items())
    ]


def _urls(sources: list[str], filename: str) -> list[str]:
    """Return the URLs of `sources` of `filename`, once each, but those urllib cannot parse."""
    urls = []
    for source in sources:
        try:
            urllib.parse.urlsplit(source)  # even when its #/ gives its name
            if "://" in source and archive_name(source) == filename and source not in urls:
                urls.append(source)
        except ValueError:
            continue
    return urls


def _fetch_source(project: Project, name: str, filename: str, digest: str) -> bool:
    """Download an archive of `name` into the source cache, from the remote storage, or else the URLs of its spec, and
    return whether it was found.
    """
    archive = project.source_cache / digest / filename
    archive.parent.mkdir(parents=True, exist_ok=True)
    # one of its own, next to it, for the commands downloading it at once
    fd, path = tempfile.mkstemp(dir=archive.parent, prefix=f".{filename}.", suffix=".part")
    os.close(fd)  # written by path
    part = Path(path)
    error = None

    try:
        with activity(f"downloading {filename}") as on_line:
            # from where it may be, until it matches
            for origin in [*remote.storages(project), *_urls(project.parsed[name].sources, filename)]:
                try:
                    if isinstance(origin, str):
                        process.download(origin, part, download_progress(on_line))
                    elif not remote.download(origin, source_path(filename, digest), part, on_line):
                        continue
                except (OSError, remote.RemoteError) as e:
                    error = e
                    continue
                if sha256_of(part) == digest:
                    part.rename(archive)
                    return True
                where = origin if isinstance(origin, str) else origin.url
                error = SourceError(f"{filename} from {where} does not match the SHA-256 of the manifest")
    finally:  # or interrupted
        part.unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # not to leave it empty
        archive.parent.rmdir()
    if error:
        msg = f"{filename} is not in the source cache, and cannot be downloaded: {error}"
        raise SourceError(msg) from error
    return False


def has_cached_source(project: Project, filename: str, digest: str) -> bool:
    """Return whether the source cache has `filename`, or raise when it has other contents than `digest`."""
    archive = project.source_cache / digest / filename
    if not archive.exists():
        return False
    os.utime(archive.parent)  # used, see xcraft clean --keep-days
    if sha256_of(archive) != digest:
        msg = f"{filename} in the source cache does not match the SHA-256 of the manifest"
        raise SourceError(msg)
    return True


def fetch_sources(project: Project, name: str, manifest: dict[str, str] | None = None) -> list[str]:
    """Put the archives of the `manifest` of `name`, its sources by default, in the source cache, and return those found
    nowhere.
    """
    if manifest is None:
        path = project.package_dirs[name] / "sources"
        manifest = read_manifest(path) if path.exists() else {}
    return [
        filename
        for filename, digest in manifest.items()
        if not has_cached_source(project, filename, digest) and not _fetch_source(project, name, filename, digest)
    ]


def _fetchable(project: Project, packages: Iterable[str]) -> set[tuple[str, str]]:
    """Return the archives of `packages` that a URL of their own spec serves, for their builds to download them, by file
    name and SHA-256: not those of the packages excluded for the architecture.
    """
    served: set[tuple[str, str]] = set()
    unserved: set[tuple[str, str]] = set()
    for name in packages:
        for archive in package_archives(project, [name]):
            fetchable = name in project.parsed and _urls(project.parsed[name].sources, archive[0])
            (served if fetchable else unserved).add(archive)
    return served - unserved


def stored_sources(
    project: Project, storage: Remote, packages: list[str] | None, *, unfetchable: bool = False
) -> dict[tuple[str, str], bool]:
    """Return whether `storage`, or the main one, has each archive of `packages`, all by default: all the builds read
    the main storage.

    With `unfetchable`, only the archives no URL of their spec serves: the others are downloaded, which checks their
    URLs. The private storage gets them all, as an embargo may use URLs not public yet.
    """
    names = packages or list(project.package_dirs)
    skipped = _fetchable(project, names) if unfetchable and not storage.private else set()
    archives = {
        source_path(*archive): archive for archive in package_archives(project, names) if archive not in skipped
    }
    main = project.config.remote.get("main")
    with activity("checking the remote storage"):
        present = remote.existing(main, list(archives)) if main and main.bucket != storage.bucket else set()
        present |= remote.existing(storage, [path for path in archives if path not in present])
    return {archive: path in present for path, archive in sorted(archives.items())}


def push_sources(
    project: Project, storage: Remote, packages: list[str] | None, *, unfetchable: bool = False
) -> list[str]:
    """Upload the cached archives of `packages` that `storage` misses, and return those missing from the source cache.
    With `unfetchable`, only those the builds could not download.
    """
    stored = stored_sources(project, storage, packages, unfetchable=unfetchable)
    absent = [archive for archive, here in stored.items() if not here and not has_cached_source(project, *archive)]
    missing = [archive for archive, here in stored.items() if not here and archive not in absent]
    for filename, digest in missing:
        with activity(f"uploading {filename}"):
            remote.upload(storage, source_path(filename, digest), project.source_cache / digest / filename)
        console.print(f"[green]↑[/] {filename}")
    if missing:
        with activity("making the pages of the directories"):
            pages.update_pages(project, storage, [f"{source_path(f, d).rsplit('/', 1)[0]}/" for f, d in missing])
    console.print(f"{len(missing)} pushed, {len(stored) - len(missing) - len(absent)} already in the remote storage")
    return [filename for filename, _ in absent]
