"""Keep pinned upstream packages available after upstream removes them. The lock selects versions from append-only
repositories, one per architecture and one for sources. Update metadata without downloading existing RPMs.
See docs/upstream-mirror-design.md.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

from xcraft import process, signing
from xcraft.buildenv import container, localrepo, repodata, rpmsign
from xcraft.display import activity, download_progress
from xcraft.process import sha256_of, thread_pool
from xcraft.project import INTERNAL
from xcraft.storage import pages, remote

if TYPE_CHECKING:
    from xcraft.buildenv.repodata import Entry
    from xcraft.project import Project, Remote
    from xcraft.signing import Signer

PREFIX = f"{INTERNAL}/upstream"
SOURCE = "Source"

type Copies = dict[str, tuple[Path | str, Entry | None]]
"""The packages to copy, by file name: a local RPM, or a path of the storage with its metadata entry."""


class UpstreamError(RuntimeError):
    """Raised when the copy cannot be read."""


def _copied(storage: Remote, directory: str) -> bool:
    """Return whether `storage` has a copy `directory`: not when it cannot be reached."""
    try:
        return remote.exists(storage, f"{PREFIX}/{directory}/repodata/repomd.xml")
    except remote.RemoteError:
        return False


def repo_file(project: Project, directory: str = "") -> str:
    """Return the definition of the copies of the storages, for the architecture of `project`, or `directory`, like
    SOURCE, disabled, which dnf would ignore otherwise, saying so: skipped when they cannot be reached. The pins are
    checked against their SHA-256, and the resolution installs nothing.
    """
    directory, source = directory or project.arch, directory == SOURCE
    return "".join(
        f"[xcraft-upstream-{name}{'-source' if source else ''}]\nname=xcraft upstream copy of {name}\n"
        f"baseurl={storage.url.rstrip('/')}/{PREFIX}/{directory}/\n"
        f"gpgcheck=0\nskip_if_unavailable=1\nmetadata_expire=0\n{'enabled=0\n' if source else ''}"
        for name in ("main", "dev")
        if (storage := project.config.remote.get(name)) and _copied(storage, directory)
    )


def read(
    storage: Remote, directory: str, work: Path, prefix: str = PREFIX, signer: tuple[str, str] | None = None
) -> tuple[dict[str, Entry], list[str]]:
    """Return the metadata entries of the packages of the copy `directory`, by SHA-256, and the paths of its metadata
    files: nothing without metadata. Of another copy, under `prefix`, whose metadata `signer` signs, if given: none of
    its entries without a signature, and an error with another one.
    """
    prefix = f"{prefix}/{directory}"
    repomd = work / "repodata/repomd.xml"
    if not remote.download(storage, f"{prefix}/repodata/repomd.xml", repomd):
        return {}, []
    try:  # unsigned, but with `signer`: its locations are checked before any download
        hrefs = list(repodata.files(repomd.read_bytes()).values())
    except (ValueError, ET.ParseError) as e:
        msg = f"{prefix}/repodata/repomd.xml: {e}"
        raise UpstreamError(msg) from e
    if signer:
        signature = repomd.with_name("repomd.xml.asc")
        if not remote.download(storage, f"{prefix}/repodata/repomd.xml.asc", signature):
            return {}, hrefs
        if not signing.signed_by(signer[1], signer[0], repomd, signature):
            msg = f"{prefix}/repodata/repomd.xml is not signed by {signer[0]}"
            raise UpstreamError(msg)
    with thread_pool(remote.REQUESTS) as pool:
        if not all(pool.map(lambda href: remote.download(storage, f"{prefix}/{href}", work / href), hrefs)):
            msg = f"{prefix}/repodata/repomd.xml lists metadata the storage does not have"
            raise UpstreamError(msg)
    if signer:
        sums = repodata.checksums(repomd.read_bytes())
        if any(sha256_of(work / href) != sums.get(href) for href in hrefs):
            msg = f"{prefix}: repository metadata does not match repomd.xml."
            raise UpstreamError(msg)
    if (entries := repodata.read(work)) is None:
        msg = f"cannot read the metadata of {prefix}"
        raise UpstreamError(msg)
    return entries, hrefs


def read_stored(
    storage: Remote, directory: str, work: Path, prefix: str = PREFIX, signer: tuple[str, str] | None = None
) -> tuple[dict[str, Entry], list[str]]:
    """Return what read() does, but the entries of the packages the storage lost."""
    entries, hrefs = read(storage, directory, work, prefix, signer)
    listed = set(remote.listing(storage, f"{prefix}/{directory}/")) if entries else set()
    return {digest: entry for digest, entry in entries.items() if repodata.location(entry) in listed}, hrefs


def stored(project: Project, storage: Remote, arches: list[str]) -> tuple[dict[str, tuple[Entry, str]], dict[str, str]]:
    """Return the packages of the copies of `arches` and the source packages, by SHA-256, with their metadata and paths
    in `storage`, and the SHA-256 of the source packages by file name: not those the storage lost.
    """
    with project.tmp_dir("upstream-copy") as work:
        found = {d: read_stored(storage, d, work / d)[0] for d in [*arches, SOURCE]}
    known = {
        digest: (entry, f"{PREFIX}/{directory}/{repodata.location(entry)}")
        for directory, entries in found.items()
        for digest, entry in entries.items()
    }
    return known, {repodata.location(entry): digest for digest, entry in found[SOURCE].items()}


def update(
    project: Project,
    storage: Remote,
    directory: str,
    work: Path,
    entries: dict[str, Entry],
    hrefs: list[str],
    copies: Copies,
    prefix: str = PREFIX,
    signer: Signer | None = None,
) -> dict[str, Entry]:
    """Add the packages `copies` to the copy `directory`, and return their metadata entries, by path in it: the new
    metadata files first, then repomd.xml, signed by `signer`, if any, and those of before the previous update deleted.
    """
    if not copies:
        return {}
    prefix, local = f"{prefix}/{directory}", work / f"new-{directory}"
    local.mkdir()
    for f, (src, _) in copies.items():
        if not isinstance(src, str):
            (local / f).parent.mkdir(parents=True, exist_ok=True)
            localrepo.link(src, local / f)
    new = {f: entry for f, (_, entry) in copies.items() if entry}
    if len(new) < len(copies):
        container.run(
            project.on_host(),  # natively: the metadata does not depend on the architecture
            "upstream-repo",
            "createrepo_c -q --general-compress-type=gz /repo",
            volumes=[f"{local}:/repo"],
            show=f"indexing the new packages of {prefix}",
        )
        made = {repodata.location(e): e for e in (repodata.read(local) or {}).values()}
        new |= {f: made[f] for f in copies if f not in new}
    with activity(f"copying {len(copies)} packages to {prefix}"):
        remote.transfer(storage, {f"{prefix}/{f}": src for f, (src, _) in copies.items()})
        metadata = work / f"repo-{directory}"
        repodata.write(metadata, {repodata.location(e): e for e in entries.values()} | new)
        written = sorted(p.relative_to(metadata).as_posix() for p in (metadata / "repodata").iterdir())
        remote.transfer(storage, {f"{prefix}/{p}": metadata / p for p in written if p != "repodata/repomd.xml"})
        remote.upload(storage, f"{prefix}/repodata/repomd.xml", metadata / "repodata/repomd.xml")
        if signer:  # right after: a reader in between fails, rather than trusting it
            signature = signer.sign_file(metadata / "repodata/repomd.xml")
            remote.upload(storage, f"{prefix}/repodata/repomd.xml.asc", signature)
        keep = {*hrefs, *written, *(["repodata/repomd.xml.asc"] if signer else [])}
        if stale := [p for p in remote.listing(storage, f"{prefix}/repodata/") if f"repodata/{p}" not in keep]:
            remote.delete(storage, [f"{prefix}/repodata/{p}" for p in stale])
    return new


def _of(project: Project, nevra: str) -> bool:
    """Return whether the binary package `nevra` is of the architecture of `project`, or one it runs, or noarch."""
    return (arch := nevra.rsplit(".", 1)[-1]) == "noarch" or project.arch.startswith(arch)


def add(project: Project, storage: Remote, rpms: list[str]) -> list[str]:
    """Add the RPMs `rpms`, by URL or path, to the copy of `storage`, and return those it has already: for the versions
    their repositories dropped before any copy, like those of a vault. They must be signed with the keys of the
    repositories.
    """
    names = {rpm: rpm.rsplit("/", 1)[-1] for rpm in rpms}
    dirs = {name: SOURCE if name.endswith(".src.rpm") else project.arch for name in names.values()}
    if wrong := [n for n in names.values() if dirs[n] != SOURCE and not _of(project, n.removesuffix(".rpm"))]:
        msg = f"RPMs for the wrong architecture. Expected {project.arch}: {', '.join(wrong)}"
        raise UpstreamError(msg)
    known: list[str] = []
    changed = False
    with project.tmp_dir("upstream-add") as work:
        (files := work / "rpms").mkdir()
        for rpm, name in names.items():
            if "://" in rpm:
                with activity(f"downloading {name}") as on_line:
                    process.download(rpm, files / name, download_progress(on_line))
            else:
                localrepo.link(Path(rpm), files / name)
        rpmsign.check_signatures(project, files, sorted(names.values()), what="upstream packages")
        for directory in sorted(set(dirs.values())):
            entries, hrefs = read_stored(storage, directory, work / f"metadata-{directory}")
            located = {repodata.location(e): digest for digest, e in entries.items()}
            copies: Copies = {}
            for name in sorted(n for n, d in dirs.items() if d == directory):
                if (digest := sha256_of(files / name)) in entries:
                    known.append(name)
                elif name in located:
                    msg = f"{name}: in the copy with the SHA-256 {located[name]}, not {digest}"
                    raise UpstreamError(msg)
                else:
                    copies[name] = (files / name, None)
            changed |= bool(update(project, storage, directory, work, entries, hrefs, copies))
    if changed:
        with activity("making the pages of the directories"):
            pages.update_pages(project, storage, [f"{PREFIX}/"])
    return known
