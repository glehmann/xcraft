"""The builds and the pinned upstream packages pushed to the remote storage, and the copies from one storage to another,
server-side.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from xcraft.buildenv import pinned, repodata, upstream_copy
from xcraft.buildenv.container import ContainerError
from xcraft.buildenv.lock import load_lock
from xcraft.builds.cache import (
    BUILD_FILES,
    build_path,
    cache_keys,
    cached_build,
    check_signed_build,
    signed_build,
    untested,
)
from xcraft.builds.devbuilds import developed
from xcraft.display import activity, console, transfers
from xcraft.distribution import publish
from xcraft.packaging import links
from xcraft.packaging.sources import package_archives, source_path
from xcraft.process import thread_pool
from xcraft.storage import pages, remote, trees

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.buildenv.lock import Pin
    from xcraft.buildenv.repodata import Entry
    from xcraft.buildenv.upstream_copy import Copies
    from xcraft.project import Project, Remote
    from xcraft.signing import Signer


UPLOADS = 4
"""The builds uploaded at once."""


def push_builds(
    project: Project, storage: Remote, packages: list[str] | None, *, signer: Signer | None, final: bool
) -> list[str]:
    """Upload the current builds of `packages`, all by default, signed by `signer`, signing again those of other keys,
    and return those not built: the final builds, but of the packages with development builds, unless `final`. The
    builds without the tests of their specs, see xcraft.builds.cache.untested(), are not built for it.
    """
    links.check_none(project, "pushing builds")
    signer = trees.required_signer(signer)
    keys, skipped = cache_keys(project), set() if final else developed(project)
    if shown := sorted(skipped & {*(packages or project.packages)}):
        console.print(f"development builds, not pushed: {', '.join(shown)}")
    names = [name for name in packages or sorted(project.packages) if name not in skipped]
    paths = {name: build_path(project, name, keys[name], signer.key) for name in names}

    # first: a build of xcraft build --fetch=needed may be in the storage only
    with activity("checking the remote storage"), thread_pool(remote.REQUESTS) as pool:
        found = pool.map(
            lambda path: trees.tree_complete(storage, path, trusted=signer, signer=signer.key), paths.values()
        )
        present = [name for name, exists in zip(paths, found, strict=True) if exists]
    if without_tests := [n for n in paths if n not in present and untested(project, n, keys[n])]:
        console.print(f"built without their tests, with --nocheck, not pushed: {', '.join(without_tests)}")
    not_built = [
        n for n in paths if n not in present and (n in without_tests or not cached_build(project, n, keys[n]).exists())
    ]
    pushed = [name for name in paths if name not in present and name not in not_built]
    with activity("signing the builds"):  # those of other keys, signed again
        builds = {name: signed_build(project, name, keys[name], signer) for name in pushed}
    for name in builds:
        check_signed_build(project, name, keys[name], signer)
    sizes = {
        name: sum(f.stat().st_size for b in BUILD_FILES for f in [build / b, *(build / b).rglob("*")] if f.is_file())
        for name, build in builds.items()
    }

    def push(name: str) -> None:
        trees.upload_tree(
            storage, paths[name], builds[name], BUILD_FILES, signer=signer, transfer=transfer, shown_as=name
        )
        console.print(f"[green]↑[/] {name}")

    with (
        transfers(f"Pushing {len(pushed)} builds", sum(sizes.values()), UPLOADS) as transfer,
        thread_pool(UPLOADS) as pool,
    ):
        list(pool.map(push, pushed))
    if pushed:
        with activity("making the pages of the directories"):
            pages.update_pages(project, storage, [f"{paths[name]}/" for name in pushed])
    console.print(f"{len(pushed)} pushed, {len(present)} already in the remote storage")
    return not_built


def copy_packages(
    project: Project, source: Remote, storage: Remote, packages: list[str] | None = None, *, builds: bool = True
) -> list[str]:
    """Copy from `source` to `storage`, server-side, the source archives and the final builds of `packages`, all those
    of the checkout by default, `storage` does not have, those signed by a key it trusts: the builds of a maintenance
    branch, made in private, released as they are, or those of the release it starts from, which its private bucket
    has as well, see docs/embargo-design.md. Without `builds`, the source archives only, of the packages of all the
    architectures by default, without preparing the project. Return the archives, and the packages whose builds, neither
    has, whole.
    """
    names = packages or sorted(project.packages if builds else project.package_dirs)
    paths_of = {source_path(*archive): archive[0] for archive in package_archives(project, names)}
    with activity("checking the remote storages"):
        absent = sorted(paths_of.keys() - remote.existing(storage, sorted(paths_of)))
        archives = sorted(remote.existing(source, absent))
    missing = [paths_of[path] for path in absent if path not in archives]
    if archives:
        with activity(f"copying {len(archives)} source archives"):
            remote.transfer(storage, {path: remote.Located(source, path) for path in archives})
    keys, trusted = (
        cache_keys(project) if builds else {},
        source.model_copy(update={"trusted_keys": storage.trusted_keys}),
    )
    paths = {
        (name, fingerprint): build_path(project, name, keys[name], fingerprint)
        for name in names
        if name in keys
        for fingerprint in storage.trusted_keys
    }
    with activity("checking the remote storages"), thread_pool(remote.REQUESTS) as pool:
        present = set(pool.map(lambda p: p if trees.tree_complete(storage, p) else None, paths.values()))
    copied = []
    for (name, fingerprint), path in paths.items():
        if path not in present:
            with activity(f"copying the build of {name}"):
                if trees.tree_complete(trusted, path, signer=fingerprint) and trees.copy_tree(
                    trusted, storage, path, signer=fingerprint
                ):
                    copied.append(path)
                    console.print(f"[green]↑[/] {name}")
    if archives or copied:
        with activity("making the pages of the directories"):
            pages.update_pages(
                project, storage, [*(f"{p.rsplit('/', 1)[0]}/" for p in archives), *(f"{p}/" for p in copied)]
            )
    console.print(f"{len(archives)} source archives and {len(copied)} builds copied")
    stored = {name for (name, _), path in paths.items() if path in present or path in copied}
    return missing + sorted({name for name in names if name in keys} - stored)


def copy_to_private(
    project: Project, storage: Remote, packages: list[str] | None = None, *, builds: bool = True
) -> None:
    """Copy to `storage`, when it is the private bucket, what the main one has of `packages`, all by default, which it
    does not: the sources and builds of the release an embargo branch starts from, for it to have all those of its
    checkout, like the others, rather than only those of the packages the branch changed. The sources only without
    `builds`, see copy_packages().
    """
    if storage.private and (main := project.config.remote.get("main")):
        copy_packages(project, main, storage, packages, builds=builds)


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


def _copied(storage: Remote, directory: str, work: Path) -> tuple[dict[str, Entry], list[str]]:
    """Return the metadata entries of the upstream copy `directory`, see upstream_copy.read(), but of the packages the
    storage lost, and the paths of its metadata files.
    """
    entries, hrefs = upstream_copy.read(storage, directory, work)
    stored = set(remote.listing(storage, f"{upstream_copy.PREFIX}/{directory}/")) if entries else set()
    return {digest: entry for digest, entry in entries.items() if repodata.location(entry) in stored}, hrefs


def push_upstream(project: Project, storage: Remote) -> list[str]:
    """Copy to `storage` the pinned packages of the architecture of `project` its copy misses, or lost, and the source
    packages of those the snapshots publish, from the store of the pinned RPMs of the machine, signed, the latest
    snapshot, or else the upstream repositories, and return the problems: the packages found nowhere, and those of the
    file names of others. The pages of the directories of the copy are updated when it changes.
    """
    pins = pinned.pins(project)
    snapshot: list[tuple[dict[str, tuple[Entry, str]], dict[str, str]]] = []

    def latest() -> tuple[dict[str, tuple[Entry, str]], dict[str, str]]:
        if not snapshot:  # read once, when needed
            snapshot.append(publish.published_packages(project, storage, None))
        return snapshot[0]

    with project.tmp_dir("upstream") as work:
        entries, hrefs = _copied(storage, project.arch, work / "metadata")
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
        new = upstream_copy.update(project, storage, project.arch, work, entries, hrefs, copies)
        changed = bool(new)
        entries |= {wanted[f][1].sha256: entry for f, entry in new.items()}
        # the source packages of those the snapshots publish, from their metadata
        binaries = {pins[n].sha256: f"{n}-{pins[n].evr}.{pins[n].arch}" for n in _published(project)}
        srpms = {repodata.sourcerpm(e): binaries[s] for s, e in entries.items() if s in binaries}
        entries, hrefs = _copied(storage, upstream_copy.SOURCE, work / "source-metadata")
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
            changed |= bool(upstream_copy.update(project, storage, upstream_copy.SOURCE, work, entries, hrefs, copies))
    if changed:
        with activity("making the pages of the directories"):
            pages.update_pages(project, storage, [f"{upstream_copy.PREFIX}/"])
    return problems
