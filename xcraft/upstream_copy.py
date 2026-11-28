"""Our copy of the pinned upstream packages, in the remote storage, for when their repositories drop them: see
docs/upstream-mirror-design.md.

A flat repository by architecture, in ``.xcraft/upstream/<arch>/``, and one of their source packages, in
``.xcraft/upstream/Source/``, append-only: every package copied stays, the lock deciding which versions are used, as
with the upstream repositories. Their metadata is updated with xcraft.repodata, from its own entries and those of the
packages copied, without downloading the packages it has. The commands getting the pins, the resolution and the pin
downloads, have it as a repository, see container.run_natively(); xcraft publish copies from it.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

from xcraft import container, localrepo, pinned, process, remote, remote_pages, repodata, signing
from xcraft.container import ContainerError
from xcraft.display import activity, download_progress
from xcraft.lock import load_lock
from xcraft.process import thread_pool
from xcraft.project import INTERNAL
from xcraft.sources import sha256_of

if TYPE_CHECKING:
    from xcraft.lock import Pin
    from xcraft.project import Project, Remote
    from xcraft.repodata import Entry
    from xcraft.signing import Signer

PREFIX = f"{INTERNAL}/upstream"
SOURCE = "Source"

type Copies = dict[str, tuple[Path | str, Entry | None]]
"""The packages to copy, by file name: a local RPM, or a path of the storage with its metadata entry."""


class UpstreamError(RuntimeError):
    """Raised when the copy cannot be read."""


def _copied(storage: Remote, directory: str) -> bool:
    """Return whether `storage` has a copy `directory`: not when it cannot be reached, like offline."""
    try:
        return remote.exists(storage, f"{PREFIX}/{directory}/repodata/repomd.xml")
    except remote.RemoteError:
        return False


def repo_file(project: Project, directory: str = "") -> str:
    """Return the definition of the copies of the storages, for the architecture of `project`, or `directory`, like
    SOURCE, whose repositories are xcraft-upstream-<storage>-source, disabled, those they have, which dnf would ignore
    otherwise, saying so: skipped still when they cannot be reached then. The pins are checked against their SHA-256,
    and the resolution installs nothing.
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
    storage: Remote, directory: str, work: Path, prefix: str = PREFIX, signer: Signer | None = None
) -> tuple[dict[str, Entry], list[str]]:
    """Return the metadata entries of the packages of the copy `directory`, by SHA-256, read in `work`, and the paths
    of its metadata files: nothing without metadata. Of another copy than the upstream one, under `prefix`, whose
    metadata is signed by `signer`, if given: none of its entries without a signature, as made before they were, and
    an error with another one.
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
        if not signing.signed_by(signer.public_key(), signer.key, repomd, signature):
            msg = f"{prefix}/repodata/repomd.xml is not signed by {signer.key}"
            raise UpstreamError(msg)
    with thread_pool(remote.REQUESTS) as pool:
        if not all(pool.map(lambda href: remote.download(storage, f"{prefix}/{href}", work / href), hrefs)):
            msg = f"{prefix}/repodata/repomd.xml lists metadata the storage does not have"
            raise UpstreamError(msg)
    if (
        signer
        and (sums := repodata.checksums(repomd.read_bytes()))
        and any(sha256_of(work / href) != sums.get(href) for href in hrefs)
    ):
        msg = f"{prefix}: metadata of other contents than its repomd.xml says"
        raise UpstreamError(msg)
    if (entries := repodata.read(work)) is None:
        msg = f"cannot read the metadata of {prefix}"
        raise UpstreamError(msg)
    return entries, hrefs


def stored(project: Project, storage: Remote, arches: list[str]) -> tuple[dict[str, tuple[Entry, str]], dict[str, str]]:
    """Return the packages of the copies of `arches` and of the source packages, by SHA-256, with their metadata and
    their paths in `storage`, and the SHA-256 of the source packages, by file name, like publish.published_packages().
    """
    known, sources = {}, {}
    with project.tmp_dir("upstream-copy") as work:
        for directory in [*arches, SOURCE]:
            for digest, entry in read(storage, directory, work / directory)[0].items():
                known[digest] = (entry, f"{PREFIX}/{directory}/{(name := repodata.location(entry))}")
                if directory == SOURCE:
                    sources[name] = digest
    return known, sources


def _published(project: Project) -> set[str]:
    """Return the pinned packages the snapshots publish, of the lock: those of the published repositories, and of the
    build environment and the build roots, with the build repository, see publish.build_dependencies().
    """
    lock, arch = load_lock(project), project.arch
    names = {*lock.runtime.get(arch, [])}
    if project.config.publish.build:
        names |= {
            *lock.image.get(arch, []), *lock.root.get(arch, []),
            *(n for names in lock.roots.of(arch).values() for n in names),
        }  # fmt: skip
    return names


def _wanted(
    entries: dict[str, Entry], files: dict[str, tuple[str, Pin]]
) -> tuple[dict[str, tuple[str, Pin]], list[str]]:
    """Return those of the pinned packages `files`, by file name, the copy of `entries` misses, and the problems: the
    file names it has with other contents.
    """
    names = {repodata.location(e): digest for digest, e in entries.items()}
    missing = {f: (n, p) for f, (n, p) in files.items() if p.sha256 not in entries}
    clashing = [f for f in missing if f in names]
    return (
        {f: missing[f] for f in missing if f not in clashing},
        [f"{f}: in the copy with the SHA-256 {names[f]}, not {missing[f][1].sha256}" for f in clashing],
    )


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
    """Add the packages `copies` to the copy `directory`, of metadata `entries` and files `hrefs`, and return their
    metadata entries, by path in it: the new metadata files first, then repomd.xml, signed by `signer`, if any, and the
    metadata files of before the previous update deleted. Of another copy than the upstream one, under `prefix`.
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


def push(project: Project, storage: Remote) -> list[str]:
    """Copy to `storage` the pinned packages of the architecture of `project` its copy misses, and the source packages
    of those the snapshots publish, from the store of the pinned RPMs of the machine, signed, the latest snapshot, or
    else the upstream repositories, and return the problems: the packages found nowhere, and those of the file names of
    others. The pages of the directories of the copy are updated when it changes.
    """
    from xcraft import publish  # noqa: PLC0415, which uses this module

    pins = pinned.pins(project)
    snapshot: list[tuple[dict[str, tuple[Entry, str]], dict[str, str]]] = []

    def latest() -> tuple[dict[str, tuple[Entry, str]], dict[str, str]]:
        if not snapshot:  # read once, when needed
            snapshot.append(publish.published_packages(project, storage, None))
        return snapshot[0]

    with project.tmp_dir("upstream") as work:
        entries, hrefs = read(storage, project.arch, work / "metadata")
        wanted, problems = _wanted(entries, {pinned.file_name(n, p): (n, p) for n, p in pins.items()})
        copies: Copies = {f: (rpm, None) for f, (n, p) in wanted.items() if (rpm := pinned.pinned_rpm(n, p))}
        if left := [f for f in wanted if f not in copies]:
            known = latest()[0]
            copies |= {f: (known[s][1], known[s][0]) for f in left if (s := wanted[f][1].sha256) in known}
        if left := {n: p for f, (n, p) in wanted.items() if f not in copies}:
            pinned.download(project, left)
            copies |= {
                f: (rpm, None) for f, (n, p) in wanted.items() if f not in copies and (rpm := pinned.pinned_rpm(n, p))
            }
        problems += [f"{f}: in no repository, nor in the store of the pinned RPMs" for f in wanted if f not in copies]
        pinned.check_signed(project, {n: p for f, (n, p) in wanted.items() if f in copies and not copies[f][1]})
        new = update(project, storage, project.arch, work, entries, hrefs, copies)
        changed = bool(new)
        entries |= {wanted[f][1].sha256: entry for f, entry in new.items()}
        # the source packages of those the snapshots publish, from their metadata
        binaries = {pins[n].sha256: f"{n}-{pins[n].evr}.{pins[n].arch}" for n in _published(project)}
        srpms = {repodata.sourcerpm(e): binaries[s] for s, e in entries.items() if s in binaries}
        entries, hrefs = read(storage, SOURCE, work / "source-metadata")
        have = {repodata.location(e) for e in entries.values()}
        if missing := {f: nevra for f, nevra in srpms.items() if f not in have}:
            known, sources = latest()
            copies = {f: (known[s][1], known[s][0]) for f in missing if (s := sources.get(f, "")) in known}
            if left := {f: nevra for f, nevra in missing.items() if f not in copies}:
                try:
                    cache = publish.download_sources(project, left)
                except ContainerError as e:
                    problems.append(f"source packages: {e}")
                else:
                    copies |= {f: (cache / f, None) for f in left if (cache / f).exists()}
            problems += [f"{f}: in no repository, nor in the latest snapshot" for f in missing if f not in copies]
            changed |= bool(update(project, storage, SOURCE, work, entries, hrefs, copies))
    if changed:
        with activity("making the pages of the directories"):
            remote_pages.update_pages(project, storage, [f"{PREFIX}/"])
    return problems


def add(project: Project, storage: Remote, rpms: list[str]) -> list[str]:
    """Add the RPMs `rpms`, by URL or path, to the copy of `storage`, and return those it has already: the source
    packages to that of the source packages, the others to that of the architecture of `project`. For the versions
    their repositories dropped before any copy, which the lock can then pin, like those of a vault. They must be signed
    with the keys of the repositories, like the pinned ones.
    """
    names = {rpm: rpm.rsplit("/", 1)[-1] for rpm in rpms}
    dirs = {name: SOURCE if name.endswith(".src.rpm") else project.arch for name in names.values()}
    if wrong := [n for n in names.values() if dirs[n] != SOURCE and not _of(project, n.removesuffix(".rpm"))]:
        msg = f"not of {project.arch}: {', '.join(wrong)}"
        raise UpstreamError(msg)
    known, changed = [], False
    with project.tmp_dir("upstream-add") as work:
        (files := work / "rpms").mkdir()
        for rpm, name in names.items():
            if "://" in rpm:
                with activity(f"downloading {name}") as on_line:
                    process.download(rpm, files / name, download_progress(on_line))
            else:
                localrepo.link(Path(rpm), files / name)
        signing.check_signatures(project, files, sorted(names.values()), what="upstream packages")
        for directory in sorted(set(dirs.values())):
            entries, hrefs = read(storage, directory, work / f"metadata-{directory}")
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
            remote_pages.update_pages(project, storage, [f"{PREFIX}/"])
    return known


def _of(project: Project, nevra: str) -> bool:
    """Return whether the binary package `nevra` is of the architecture of `project`: of its own, like x86_64 for
    x86_64_v2, or noarch.
    """
    return (arch := nevra.rsplit(".", 1)[-1]) == "noarch" or project.arch.startswith(arch)
