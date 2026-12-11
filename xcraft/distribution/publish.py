"""Publishing: snapshots of the distribution, made of our builds and the upstream packages they need.

A snapshot covers all the architectures, like the repositories of XCP-ng 8.3: its repository ``base/`` has the
binaries of each architecture, self-contained, in ``base/<arch>/``, and the sources of all of them in
``base/Source/``. It is published as ``repos/<release>/<stage>/<date>[.<n>]/`` in the remote storage, and copied as
``repos/<release>/<stage>/latest/``, see xcraft.distribution.upload. All snapshots are kept: the storage stores
identical files once, and files already in the storage are copied there rather than uploaded.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from rich.markup import escape

from xcraft.buildenv import container, localrepo, pinned, repodata, resolution, upstream_copy
from xcraft.buildenv.buildlock import builds_path, load_builds
from xcraft.buildenv.container import BUILDENV, run_natively, source_repos
from xcraft.buildenv.localrepo import extra_rpms, fresh_dir
from xcraft.buildenv.lock import load_lock, lock_path
from xcraft.buildenv.rpmsign import check_signatures
from xcraft.builds import buildid, buildkey, devbuilds, scheduler
from xcraft.builds.cache import (
    BUILD_FILES,
    BuildError,
    build_packages,
    build_path,
    build_signers,
    cached_build,
    check_signed_build,
    is_dev_build,
    latest_build,
    signed_build,
)
from xcraft.display import activity, console
from xcraft.distribution import upstream_signed
from xcraft.process import code_hash, sha256_of, thread_pool
from xcraft.signing import KEY_FILE, Signer, dev_signer, signer_key_file
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable

    from xcraft.buildenv.lock import Pin
    from xcraft.buildenv.repodata import Entry
    from xcraft.builds.scheduler import Fetch
    from xcraft.project import Project, Remote

REPO = "base"
"""The repository of our packages, and of the upstream ones they need, in the snapshots."""
BUILD = "build"
"""The repository of the upstream packages the builds of ours need, which the base one does not have."""
ISO_DIR = "iso"
"""The ISOs in a local snapshot, by architecture, published apart from its repositories."""


_MODULES = (
    "distribution/publish.py", "buildenv/localrepo.py", "buildenv/repodata.py", "distribution/upstream_signed.py",
    "distribution/contents.py", "commands/publish.py",
)  # fmt: skip
"""The modules making the snapshots, their .repo and contents files: whole, rather than a list of what they use, easy
to get incomplete."""


def snapshot_key(project: Project, keys: dict[str, str], *, signer: Signer | None, build: bool, dev: bool) -> str:
    """Return the key of the snapshot of the platform of `project`, with the cache `keys` of our packages: what it is
    made of, read without its packages, nor containers. Of dev mode with `dev`, whose packages keep their signatures,
    even without development builds.
    """
    lock = load_lock(project)
    data = [
        project.platform, project.config.platforms, keys, lock.sources, lock.runtime.get(project.arch, []),
        project.config.publish.name, project.config.publish.extra, project.config.iso.installer,
        {n: e.model_dump() for n, e in project.config.extra_upstream.items()},
        {n: repo.model_dump() for n, repo in project.repos.items()},
        {n: p.text() for n, p in lock.binaries.get(project.arch, {}).items()},
        signer.key if signer else None, build, dev, code_hash(BUILDENV),
        [(Path(__file__).parent.parent / module).read_text() for module in _MODULES],
    ]  # fmt: skip
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def trusted_key(project: Project, signer: Signer | None) -> Signer | None:
    """Return the key the trees of the storage are trusted signed with, besides those of xcraft.toml: the one signing
    the snapshot, or the developer's.
    """
    return signer or dev_signer(project)


def snapshot_tree(project: Project, kind: str, name: str) -> str:
    """Return the path of a snapshot in the storage, of its repositories or its ISOs: `kind` is repos or isos."""
    return f"{kind}/{project.config.publish.release}/{project.config.publish.stage}/{name}"


def _download(
    project: Project,
    files: dict[str, str],
    on_line: Callable[[str], None],
    *,
    source: bool,
    available: bool = False,
    digests: dict[str, str] | None = None,
) -> Path:
    """Download the upstream packages `files`, as file name: NEVRA, to their cache, and return it: those found only,
    if `available`, without failing for the others. A copy of the storage is taken only with its SHA-256 of `digests`,
    by file name, if there: one of an older build under the same name is not, rather than the one of the repositories.

    Those not in the cache come from the latest snapshot, for the source packages, as published, the upstream copy,
    see xcraft.buildenv.upstream_copy, or from the repositories, which may not have them anymore, after an update, while
    the storage may not be there: natively, for any architecture. The snapshots have the binary packages signed by our
    key, not the originals. The signatures of the source packages are checked before the cache, which would keep a bad
    one.
    """
    cache = project.state / ("cache/srpms" if source else "cache/rpms")
    if not (missing := {f: nevra for f, nevra in files.items() if not (cache / f).exists()}):
        return cache
    with project.tmp_dir("download") as work:
        if storage := project.config.remote.get("main"):
            latest, directory = snapshot_tree(project, "repos", "latest"), "Source" if source else project.arch
            copy = f"{upstream_copy.PREFIX}/{directory}"
            paths = [*([f"{latest}/{REPO}/{directory}", f"{latest}/{BUILD}/{directory}"] if source else []), copy]

            def fetch(f: str) -> None:
                for path in paths:  # where it is, if anywhere
                    if not remote.download(storage, f"{path}/{f}", work / f):
                        continue
                    if (expected := (digests or {}).get(f)) is None or sha256_of(work / f) == expected:
                        on_line(f)
                        return
                    (work / f).unlink()

            with contextlib.suppress(remote.RemoteError), thread_pool(remote.REQUESTS) as pool:
                list(pool.map(fetch, missing))
        if left := sorted({nevra for f, nevra in missing.items() if not (work / f).exists()}):
            options = [*(["--source"] if source else []), *(["--setopt=strict=0"] if available else [])]
            run_natively(
                project,
                "download",
                ["dnf", "-q", "download", f"--forcearch={project.arch}", *options, "--destdir", "/work", *left],
                volumes=[f"{work}:/work"],
                show=f"downloading {len(left)} upstream {'source ' if source else ''}packages of {project.arch}",
                repos=source_repos(project.repos) if source else None,
            )
        found = [f for f in missing if (work / f).exists()]
        locked = pinned.pins(project)
        unsigned = {_nevra(locked, name) for name in pinned.unsigned(project)}
        if source and (checked := [f for f in found if missing[f] not in unsigned]):
            check_signatures(project, work, checked, what="upstream source packages")
        cache.mkdir(parents=True, exist_ok=True)
        for f in found:
            (work / f).rename(cache / f)
    return cache


def _nevra(packages: dict[str, Pin], name: str) -> str:
    return f"{name}-{packages[name].evr}.{packages[name].arch}"


def _rpm_name(packages: dict[str, Pin], name: str) -> str:
    return f"{name}-{packages[name].evr.split(':')[-1]}.{packages[name].arch}.rpm"


def as_pinned(packages: dict[str, Pin], name: str, entry: Entry) -> bool:
    """Return whether the metadata `entry` is the one of the package `name` as pinned in `packages`: its name,
    epoch-version-release, architecture and location, which forged metadata of the upstream copy, unsigned, could
    change, for a package of the pinned SHA-256: its file name, in the directory of the SHA-256 of its original for a
    signed copy, see xcraft.distribution.upstream_signed.path().
    """
    pin = packages[name]
    return repodata.nevra(entry) == (name, pin.evr, pin.arch) and bool(
        re.fullmatch(rf"([0-9a-f]{{64}}/)?{re.escape(_rpm_name(packages, name))}", repodata.location(entry))
    )


def _upstream_rpms(project: Project, names: list[str], on_line: Callable[[str], None]) -> list[Path]:
    """Return the RPMs of pinned upstream packages: from the cache, the latest snapshot, or the repositories."""
    locked = pinned.pins(project)
    rpms = {name: _rpm_name(locked, name) for name in names}
    cache = _download(
        project,
        {rpms[name]: _nevra(locked, name) for name in names},
        on_line,
        source=False,
        digests={rpms[name]: locked[name].sha256 for name in names},
    )
    for name in names:
        if sha256_of(cache / rpms[name]) != locked[name].sha256:
            (cache / rpms[name]).unlink()
            msg = f"{rpms[name]} does not have the SHA-256 of its pin in the lock"
            raise BuildError(msg)
    return [cache / rpm for rpm in rpms.values()]


def download_sources(project: Project, files: dict[str, str]) -> Path:
    """Download those of the upstream source packages `files`, as file name: NEVRA of one of their binary packages,
    that are found, to their cache, and return it, like _download().
    """
    return _download(project, files, lambda _: None, source=True, available=True)


def _srpm_names(project: Project, names: list[str]) -> dict[str, str]:
    """Return the source packages of the locked upstream packages `names`, as in the metadata of the repositories,
    natively, for any architecture.
    """
    if not names:  # dnf repoquery would list everything
        return {}
    locked = pinned.pins(project)
    nevras = {name: _nevra(locked, name) for name in names}
    with project.tmp_dir("srpms") as work:
        run_natively(
            project,
            "srpms",
            [
                "bash",
                "-c",
                (
                    f"dnf -q repoquery --forcearch={project.arch} --qf '%{{name}} %{{sourcerpm}}' "
                    f"{shlex.join(nevras.values())} > /work/srpms"
                ),
            ],
            volumes=[f"{work}:/work"],
            show=f"looking for the source packages of {len(names)} upstream packages of {project.arch}",
        )
        lines = (work / "srpms").read_text().splitlines()
    srpms = {n: srpm for n, srpm in (line.split() for line in lines if line) if n in nevras}
    if unknown := sorted(set(names) - srpms.keys()):
        msg = f"no source package for: {', '.join(unknown)}"
        raise BuildError(msg)
    return srpms


def _signed_build(project: Project, signer: Signer, name: str, key: str, *, storage: Remote | None) -> Path:
    """Return the build of `name` with `key` signed by `signer`, see xcraft.builds.cache.signed_build(): with `storage`,
    pushed there when it does not have it.
    """
    signed = signed_build(project, name, key, signer)
    path = build_path(project, name, key, signer.key)
    if storage and not trees.tree_exists(storage, path, trusted=signer, signer=signer.key):
        check_signed_build(project, name, key, signer)
        trees.upload_tree(storage, path, signed, BUILD_FILES, signer=signer)
    return signed


def build_dependencies(project: Project) -> list[str]:
    """Return the upstream packages the builds of ours need, but those of the base repository.

    Those are the packages of the image of the build environment, of its root and of the build roots, but the
    upstream ones ours replace, like kernel-headers.
    """
    resolved, runtime = resolution.resolve(project), load_lock(project).runtime.get(project.arch, [])
    ours = {binary.name for package in project.packages.values() for binary in package.binaries}
    needed = {*resolved.image, *resolved.root, *(n for names in resolved.buildroots.values() for n in names)}
    return sorted(needed - ours - {*runtime})


def _check_installable(project: Project, repos: list[Path]) -> None:
    """Check each package of the last repository of `repos` can be installed from them alone, on the architecture of
    `project`: a noarch package may need one of another architecture, which some have only.

    That only needs their metadata: those of a remote snapshot do not have all their packages.
    """
    # named after their checksums
    inputs = [
        sorted(p.name for p in (repo / "repodata").iterdir() if not p.name.startswith("repomd.xml")) for repo in repos
    ]
    key = hashlib.sha256(
        json.dumps(
            [project.config.base_image, project.arch, (BUILDENV / "installable.py").read_text(), inputs]
        ).encode()
    ).hexdigest()
    checked = project.state / "cache/checks/installable" / key
    if checked.exists():
        return
    with project.tmp_dir("snapshot") as work:
        run_natively(
            project,
            "snapshot",
            ["python3", "/xcraft/installable.py", project.arch, "/work/errors.json"]
            + [f"/repos/{i}" for i in range(len(repos))],
            volumes=[*(f"{repo}:/repos/{i}:ro" for i, repo in enumerate(repos)), f"{work}:/work"],
            show=f"checking that {repos[-1].parent.name}/{repos[-1].name} is self-contained",
        )
        errors = json.loads((work / "errors.json").read_text())
    if errors:
        for package, error in sorted(errors.items()):
            console.print(f"[red]✗[/] {escape(f'{package}: {error}')}")
        msg = f"the snapshot is not self-contained: {len(errors)} packages cannot be installed from it"
        raise BuildError(msg)
    checked.parent.mkdir(parents=True, exist_ok=True)
    checked.touch()


def partial_keys(project: Project, only: list[str], dev: str | None) -> tuple[dict[str, str], list[str]]:
    """Return the keys of the builds of our packages of a partial snapshot, with those to build: those of `only` at
    their keys, and the others at theirs when built, or else at their latest builds of the version of their specs,
    whatever they are built against, or at their keys still, to build, or fetch, without any. With the development
    builds `dev`, if any.
    """
    keys, _ = devbuilds.dev_keys(project, dev)
    ids = buildid.read(project)
    latest = {
        name: found
        for name in project.packages
        if name not in only
        and not cached_build(project, name, keys[name]).exists()
        and (evr := ids[name].evr if name in ids else None)
        and (found := latest_build(project, name, evr))
    }
    return {**{n: keys[n] for n in project.packages}, **latest}, sorted(n for n in project.packages if n not in latest)


def _built(
    project: Project,
    *,
    fetch: Fetch,
    dev: str | None,
    nocheck: bool,
    only: list[str] | None = None,
    build_missing: bool = True,
) -> dict[str, str]:
    """Build or fetch our packages, but only fetch them on the platforms the host emulates, or without
    `build_missing`, and return their keys: with
    the development builds of the identifier `dev`, if any, without the tests of their specs with `nocheck`. Those
    whose specs exclude the platform are not built there, though keyed like on the others. With `only`, those packages
    only, but those without any build, without what they are built against: the others are their latest builds, see
    partial_keys().
    """
    resolution.prepare(project)
    names = sorted(project.packages) if only is None else partial_keys(project, only, dev)[1]
    results, keys, _ = scheduler.build(
        project,
        names,
        with_deps=only is None,
        build_missing=project.native and build_missing,
        fetch=fetch,
        dev=dev,
        nocheck=nocheck,
    )
    if failed := [r.name for r in results if r.failed]:
        msg = f"not built for {project.arch}: {', '.join(failed)}"
        raise RuntimeError(msg)
    if only is not None:  # once built
        keys, current = partial_keys(project, only, dev)[0], devbuilds.dev_keys(project, dev)[0]
        if outdated := sorted(n for n in project.packages if keys[n] != current[n]):
            console.print(f"[yellow]partial snapshot[/]: using earlier cached builds for {', '.join(outdated)}")
    return {name: keys[name] for name in project.packages}


def _built_all(
    platforms: list[Project],
    *,
    fetch: Fetch,
    dev: str | None,
    nocheck: bool,
    only: list[str] | None = None,
    build_missing: bool = True,
) -> list[dict[str, str]]:
    """Return the keys of our packages of all the `platforms`, built or fetched like _built(), again until the lock of
    the builds stops changing: what the builds of a platform record changes the keys of the others.
    """
    for _ in range(3):
        recorded = load_builds(platforms[0])
        keys = [
            _built(platform, fetch=fetch, dev=dev, nocheck=nocheck, only=only, build_missing=build_missing)
            for platform in platforms
        ]
        if load_builds(platforms[0]) == recorded:
            return keys
    msg = (
        "the lock of the builds still changes after 3 rounds of the builds of all the architectures, so the keys of "
        "the packages don't settle"
    )
    raise RuntimeError(msg)


def _summary(dest: Path, built: list[tuple[Project, dict[str, str]]], *, build: bool) -> None:
    console.print(
        f"[bold green]✓[/] snapshot in {dest}: "
        + ", ".join(
            f"{p.arch}: {len(keys)} packages, {len(load_lock(p).runtime.get(p.arch, []))} upstream ones"
            + (f", and {len(build_dependencies(p))} to build them" if build else "")
            for p, keys in built
        )
    )


class CheckoutState(NamedTuple):
    """What a snapshot is made of in the checkout, which its keys, and those of its ISOs, are computed from: the hashes
    of the package directories and xcraft.toml as its builds start, and the locks once they are done, which they
    change.
    """

    directories: dict[str, str]
    config: bytes
    locks: bytes


def _locks(project: Project) -> bytes:
    """Return the content of the lock and of the lock of the builds."""
    return b"\0".join(
        path.read_bytes() if path.exists() else b"" for path in (lock_path(project), builds_path(project))
    )


def checkout_state(project: Project) -> CheckoutState:
    """Return the state of the checkout now."""
    return CheckoutState(buildkey.directories(project), (project.root / "xcraft.toml").read_bytes(), _locks(project))


def check_checkout(project: Project, checkout: CheckoutState) -> None:
    """Raise when the checkout is no longer in the state `checkout`, changed by another command, like git checkout:
    what was made of it would get the keys of the new one.
    """
    if checkout != checkout_state(project):
        msg = (
            "the checkout changed while the snapshot was made, so the snapshot is of the checkout before the change: "
            "run again"
        )
        raise BuildError(msg)


class StoredFile(NamedTuple):
    """A file of the remote storage: its path there, or in the main bucket, and its SHA-256."""

    path: str | remote.Located
    digest: str


def _put(storage: Remote | None, source: Path | str | remote.Located, dest: Path, digest: str) -> None:
    """Put the local file `source`, or the one of `storage`, or of another storage, as `dest`, checking its SHA-256."""
    if isinstance(source, Path):
        localrepo.link(source, dest)
        return
    storage, path = source if isinstance(source, remote.Located) else (storage, source)
    if not (storage and remote.download(storage, path, dest)) or sha256_of(dest) != digest:
        msg = f"{source} is missing or corrupted in the storage"
        raise BuildError(msg)


@dataclass
class _Assembler:
    """A snapshot, signed by `signer`, if any, copying the packages `storage` has, if any: the packages the storage
    misses, all without one, in its directory, and the metadata of all of them. Our packages are signed by `signer`,
    unless `keep`, or without it: they keep the signatures of their builds then, whose keys are in `signers`.
    """

    project: Project
    dest: Path
    signer: Signer | None
    storage: Remote | None
    known: dict[str, tuple[Entry, str | remote.Located]]
    """The metadata of the packages of the latest snapshot and of the upstream copy, by SHA-256, with their paths in
    the storage, or in the main bucket."""
    sources: dict[str, str]
    """The SHA-256 of the source packages of the latest snapshot and of the upstream copy, by file name."""
    keep: bool = False
    with_sources: bool = True
    """Whether the snapshot has the source packages, which the ISOs do not need."""
    main: Remote | None = None
    """The main bucket, which the snapshot of another one copies our final builds from, in dev mode."""
    signers: dict[str, str] = field(default_factory=dict)
    """The public keys of the signers of our packages, by fingerprint, when they keep their signatures."""
    stored: dict[str, dict[str, StoredFile]] = field(default_factory=dict)
    """The packages the storage has, by repository and file name, with their paths there and SHA-256."""
    copies: dict[str, StoredFile] = field(default_factory=dict)
    """Our packages of the main bucket, by path in the snapshot, put in its directory too, for their metadata."""

    def has(self, repo: str, name: str) -> bool:
        """Return whether the repository `repo` of the snapshot has the package `name`."""
        return name in self.stored.get(repo, {}) or (self.dest / repo / name).exists()

    def copy_stored(self, repo: str, name: str, digest: str) -> bool:
        """Add the package `name` with `digest` to `repo`, and return whether the storage has it, with its metadata,
        like in the latest snapshot, which it is copied and downloaded from, rather than from a build the storage may
        have lost: otherwise, it must be put in the directory of the repository.
        """
        if digest not in self.known:
            return False
        self.stored.setdefault(repo, {})[name] = StoredFile(self.known[digest][1], digest)
        return True

    def index(self, repo: str) -> Path:
        """Write the metadata of `repo`, signed by `signer`, if any, and return its directory."""
        path = self.dest / repo
        path.mkdir(parents=True, exist_ok=True)
        entries = {name: self.known[stored.digest][0] for name, stored in self.stored.get(repo, {}).items()}
        if rpms := sorted(path.glob("*.rpm")):
            container.run(
                self.project.on_host(),  # natively: the metadata does not depend on the architecture
                "repo",
                "createrepo_c -q --general-compress-type=gz /repo",
                volumes=[f"{path}:/repo"],
                show=f"indexing the new packages of {repo}",
            )
            local = repodata.read(path) or {}
            entries |= {rpm.name: local[sha256_of(rpm)] for rpm in rpms}
        repodata.write(path, entries)
        if self.signer:
            self.signer.sign_file(path / "repodata/repomd.xml")
        return path

    def files(self) -> dict[str, StoredFile]:
        """Return the packages the storage has, by path in the snapshot, with their paths there and SHA-256."""
        stored = {f"{repo}/{name}": stored for repo, files in self.stored.items() for name, stored in files.items()}
        return self.copies | stored

    def add_ours(self, project: Project, keys: dict[str, str]) -> None:
        """Add our packages, with their `keys`, to the base repository of the platform of `project`, and their
        sources.
        """
        arch = f"{REPO}/{project.arch}"
        for repo in (arch, f"{REPO}/Source") if self.with_sources else (arch,):
            (self.dest / repo).mkdir(parents=True, exist_ok=True)
        local: dict[str | None, list[str]] = {}  # by public key
        signing = self.signer and not self.keep
        with activity(
            f"signing our packages for {project.arch}" if signing else "getting our packages", log=True
        ) as on_line:
            if (storage := self.storage) and (signer := self.signer) and signing:  # their manifests, checked once
                trusted = trusted_key(project, signer)
                builds = [build_path(project, n, k, signer.key) for n, k in keys.items()]
                with thread_pool(remote.REQUESTS) as pool:
                    list(pool.map(lambda tree: trees.read_manifest(storage, tree, trusted=trusted), builds))
            for name in sorted(keys):
                on_line(name)
                public_key, files = self._add_build(project, name, keys[name])
                local.setdefault(public_key, []).extend(files)
        # those of the storage are in trees it trusts: checked when signed
        for public_key, files in local.items():
            if public_key:
                check_signatures(project, self.dest, files, what="packages of ours", public_key=public_key)

    def _add_build(self, project: Project, name: str, key: str) -> tuple[str | None, list[str]]:
        """Add the build of `name` with `key`, of the platform of `project`, and return the public key of its signer,
        if any, with the files put in the directory of the snapshot: those the storage misses.
        """
        repos = {"RPMS": f"{REPO}/{project.arch}"} | ({"SRPMS": f"{REPO}/Source"} if self.with_sources else {})
        tree, files, fingerprint = self._build_files(project, name, key)
        local = []
        for path, digest in sorted(files.items()):
            repo, file = repos.get(path.split("/")[0]), Path(path).name
            if not repo or (repo == repos.get("SRPMS") and self.has(repo, file)):
                continue
            at = (
                tree / path
                if isinstance(tree, Path)
                else remote.Located(tree.storage, f"{tree.path}/{path}")
                if isinstance(tree, remote.Located)
                else f"{tree}/{path}"
            )
            if not self.copy_stored(repo, file, digest):
                _put(self.storage, at, self.dest / repo / file, digest)
                local.append(f"{repo}/{file}")
                if isinstance(at, remote.Located):
                    self.copies[f"{repo}/{file}"] = StoredFile(at, digest)
        if self.signer and not self.keep:
            return self.signer.public_key(), local
        if isinstance(tree, remote.Located) and fingerprint:
            public_key = self.signers.get(fingerprint) or trees.public_key(tree.storage, fingerprint)
        elif isinstance(tree, Path) and (tree / KEY_FILE).exists():
            fingerprint, public_key = tree.parents[2].name, (tree / KEY_FILE).read_text()
        else:  # a build of before the signed builds
            return None, local
        if public_key:
            self.signers[fingerprint] = public_key
        return public_key, local

    def _build_files(
        self, project: Project, name: str, key: str
    ) -> tuple[Path | str | remote.Located, dict[str, str], str | None]:
        """Return the directory of the files of the build of `name` with `key`, signed by `signer`, if any, in the
        storage, or the local one when there is no storage, or it misses it: signed now, and pushed there; with its
        files, by path in it, and their SHA-256, and the key signing those of the main bucket. With `keep`, a final
        build of the main bucket is there, signed by a key it trusts, like CI's, for the snapshots of another bucket,
        rather than uploaded again.
        """
        if self.keep and (main := self.main) and not is_dev_build(key):
            trusted = trusted_key(project, self.signer)
            for fingerprint in build_signers(project):
                root, files = trees.read_tree(
                    main, build_path(project, name, key, fingerprint), trusted=trusted, signer=fingerprint
                )
                if files:
                    return remote.Located(main, root), files, fingerprint
        if self.storage and self.signer and not self.keep:
            path, trusted = build_path(project, name, key, self.signer.key), trusted_key(project, self.signer)
            root, files = trees.read_tree(self.storage, path, trusted=trusted, signer=self.signer.key)
            if files:
                return root, files, None
        if not cached_build(project, name, key).exists() and not scheduler.fetch_build(project, name, key):
            msg = f"the build of {name} is neither cached nor in the remote storage"
            raise BuildError(msg)
        local = (
            _signed_build(project, self.signer, name, key, storage=self.storage)
            if self.signer and not self.keep
            else cached_build(project, name, key)
        )
        return local, build_packages(local), None

    def add_upstream(
        self, project: Project, names: list[str], repo: str, source: str, extra: list[Path] | None = None
    ) -> None:
        """Add the upstream packages `names` to `repo`, and their sources to `source`, checking the signatures of
        those the storage misses: those it has were when added. Signed by `signer` in final mode, unless `keep`: their
        sources keep their signatures. With the `extra` RPMs, neither ours nor from the repositories, trusted by the
        SHA-256 of xcraft.toml, without sources, signed too. Their sources are not added without `with_sources`.
        """
        locked, unsigned = pinned.pins(project), pinned.unsigned(project)
        rpms = {name: _rpm_name(locked, name) for name in names}
        extras = {sha256_of(rpm): rpm for rpm in extra or []}
        (self.dest / repo).mkdir(parents=True, exist_ok=True)
        added = []
        if self.signer and not self.keep:
            self._add_signed_upstream(project, self.signer, names, repo, rpms, extras)
        else:
            for digest, rpm in extras.items():
                if not self.copy_stored(repo, rpm.name, digest):
                    localrepo.link(rpm, self.dest / repo / rpm.name)
            missing = [
                name
                for name in names
                if not (
                    (digest := locked[name].sha256) in self.known
                    and as_pinned(locked, name, self.known[digest][0])
                    and self.copy_stored(repo, rpms[name], digest)
                )
            ]
            with activity(f"getting the upstream packages for {repo}", log=True) as on_line:
                for rpm in _upstream_rpms(project, missing, on_line):
                    localrepo.link(rpm, self.dest / repo / rpm.name)
            added = [f"{repo}/{rpms[name]}" for name in missing if name not in unsigned]
        if self.with_sources:
            # as the metadata of the packages added say, those signed again too
            added_digests = {
                name: stored.digest for name in names if (stored := self.stored.get(repo, {}).get(rpms[name]))
            }
            srpms = {
                name: repodata.sourcerpm(self.known[digest][0])
                for name in names
                if (digest := added_digests.get(name, locked[name].sha256)) in self.known
            }
            # or else as the headers of those put in the snapshot say, signed again here too
            srpms |= {
                name: srpm
                for name in names
                if name not in srpms
                and (rpm := self.dest / repo / rpms[name]).is_file()
                and (srpm := localrepo.rpm_header(rpm).get("sourcerpm"))
            }
            with activity(f"getting their sources, for {source}", log=True) as on_line:
                srpms |= _srpm_names(project, [name for name in names if not srpms.get(name)])
                new = {
                    srpm: _nevra(locked, name)
                    for name, srpm in srpms.items()
                    if not self.has(source, srpm) and not self.copy_stored(source, srpm, self.sources.get(srpm, ""))
                }
                cache = _download(project, new, on_line, source=True)
                (self.dest / source).mkdir(parents=True, exist_ok=True)
                for srpm in new:
                    localrepo.link(cache / srpm, self.dest / source / srpm)
                added += [f"{source}/{srpm}" for name, srpm in srpms.items() if srpm in new and name not in unsigned]
        check_signatures(project, self.dest, added, what="upstream packages")

    def _add_signed_upstream(
        self,
        project: Project,
        signer: Signer,
        names: list[str],
        repo: str,
        rpms: dict[str, str],
        extras: dict[str, Path],
    ) -> None:
        """Add the upstream packages `names`, named `rpms`, and the extra RPMs `extras`, by SHA-256, to `repo`, signed
        by `signer`: the copies of the storage, or else signed now, once, from the originals, whose signatures are
        checked first, but those of the extra RPMs, see xcraft.distribution.upstream_signed, and pushed there.
        """
        locked = pinned.pins(project)
        originals = {name: locked[name].sha256 for name in names}
        files = {originals[name]: rpms[name] for name in names} | {d: rpm.name for d, rpm in extras.items()}
        with project.tmp_dir("upstream-signed-copies") as work:
            known = upstream_signed.read(project, self.storage, signer, work / "metadata") if self.storage else ({}, [])
            named = {original: name for name, original in originals.items()}
            copies = {
                original: copy
                for original, copy in upstream_signed.by_original(known[0]).items()
                if original in extras or (original in named and as_pinned(locked, named[original], copy[0]))
            }
            missing = [name for name in names if originals[name] not in copies]
            todo = {d: rpm for d, rpm in extras.items() if d not in copies}
            if todo or missing:
                with activity(f"signing the upstream packages of {repo}", log=True) as on_line:
                    if missing:
                        found = _upstream_rpms(project, missing, on_line)
                        unsigned = {_rpm_name(locked, n) for n in pinned.unsigned(project)}
                        checked = [rpm.name for rpm in found if rpm.name not in unsigned]
                        check_signatures(project, found[0].parent, checked, what="upstream packages")
                        todo |= {originals[n]: rpm for n, rpm in zip(missing, found, strict=True)}
                    made = upstream_signed.signed(project, signer, todo)
                if self.storage:
                    copies |= upstream_signed.push(project, self.storage, signer, made, work, known)
                else:
                    for original, rpm in made.items():
                        localrepo.link(rpm, self.dest / repo / files[original])
        for original, file in files.items():
            if original in copies:
                entry, digest = copies[original]
                self.known.setdefault(digest, (entry, upstream_signed.path(project, signer, repodata.location(entry))))
                self.copy_stored(repo, file, digest)


def _fetch_metadata(work: Path, repo: str, fetch: Callable[[str], bool]) -> bool:
    """Download the metadata of `repo` to `work` with `fetch`, and return whether it got it all."""
    if not fetch(repomd := f"{repo}/repodata/repomd.xml"):
        return False
    hrefs = repodata.files((work / repomd).read_bytes()).values()
    with thread_pool(remote.REQUESTS) as pool:
        return all(pool.map(fetch, [f"{repo}/{href}" for href in hrefs]))


def _published_repos(
    project: Project, storage: Remote, latest: str, manifest: dict[str, str], stored: set[str]
) -> dict[str, dict[str, Entry] | None]:
    """Return the metadata of the packages of each repository of the snapshot `latest`, by SHA-256, by repository
    path in the snapshot, for those of its `manifest` that the storage has, `stored`, see published_repos(): None for
    a repository whose metadata cannot be read.
    """
    repos: dict[str, dict[str, Entry] | None] = {}
    with project.tmp_dir("previous") as work, activity(f"reading the metadata of {latest}", log=True):

        def fetch(path: str) -> bool:
            # of the manifest only, whose paths stay in the tree
            return (
                path in manifest
                and remote.download(storage, f"{latest}/{path}", work / path)
                and (sha256_of(work / path) == manifest[path])
            )

        for repo in (f.removesuffix("/repodata/repomd.xml") for f in manifest if f.endswith("/repodata/repomd.xml")):
            hrefs = {}
            if not _fetch_metadata(work, repo, fetch):
                listed = [f.removeprefix(f"{repo}/") for f in manifest if f.startswith(f"{repo}/repodata/")]
                with thread_pool(remote.REQUESTS) as pool:
                    found = (hrefs := repodata.named(listed)) and all(
                        pool.map(fetch, [f"{repo}/{href}" for href in hrefs.values()])
                    )
                if not found:
                    repos[repo] = None
                    continue
            read = repodata.read(work / repo, hrefs)
            repos[repo] = read and {
                digest: entry
                for digest, entry in read.items()
                if manifest.get(path := f"{repo}/{repodata.location(entry)}") == digest and path in stored
            }
    return repos


def published_repos(
    project: Project,
    storage: Remote,
    signer: Signer | None,
    tree: str | None = None,
    manifest: dict[str, str] | None = None,
) -> dict[str, dict[str, Entry] | None]:
    """Return the metadata of the packages of each repository of the latest snapshot, or of the snapshot `tree`, by
    SHA-256, by repository path in the snapshot: a package several repositories have, like a noarch one, is in each.
    Read like published_packages(), but None for a repository whose metadata cannot be read.
    """
    latest = tree or snapshot_tree(project, "repos", "latest")
    if manifest is None:
        manifest = trees.read_manifest(storage, latest, trusted=trusted_key(project, signer))
    stored = set(remote.listing(storage, f"{latest}/")) if manifest else set()
    return _published_repos(project, storage, latest, manifest, stored)


def published_packages(
    project: Project,
    storage: Remote,
    signer: Signer | None,
    tree: str | None = None,
    manifest: dict[str, str] | None = None,
) -> tuple[dict[str, tuple[Entry, str]], dict[str, str]]:
    """Return the metadata of the packages of the latest snapshot, or of the snapshot `tree`, by SHA-256, with their
    paths in the storage, and the SHA-256 of its source packages, by file name.

    Only the metadata matching its trusted manifest, or the `manifest` given, is read, for the packages with the
    SHA-256 of the manifest: none of a repository whose metadata Python cannot decompress, like zstd before Python
    3.14. A repository whose repomd.xml is not the manifest's anymore is read from the metadata files it lists. Not
    the packages the storage lost.
    """
    latest = tree or snapshot_tree(project, "repos", "latest")
    if manifest is None:
        manifest = trees.read_manifest(storage, latest, trusted=trusted_key(project, signer))
    stored = set(remote.listing(storage, f"{latest}/")) if manifest else set()
    known = {
        digest: (entry, f"{latest}/{repo}/{repodata.location(entry)}")
        for repo, entries in _published_repos(project, storage, latest, manifest, stored).items()
        for digest, entry in (entries or {}).items()
    }
    sources = {
        Path(f).name: digest
        for f, digest in manifest.items()
        if f.startswith((f"{REPO}/Source/", f"{BUILD}/Source/")) and f in stored
    }
    return known, sources


def _with_copy(
    platforms: list[Project], storage: Remote, signer: Signer | None, main: Remote | None
) -> tuple[dict[str, tuple[Entry, str | remote.Located]], dict[str, str]]:
    """Return the packages of the latest snapshot, like published_packages(), and those of the upstream copy of the
    storage, and of the `main` bucket, if any, for the architectures of `platforms`: copied from there, without being
    uploaded.
    """
    arches = [p.arch for p in platforms]
    known: dict[str, tuple[Entry, str | remote.Located]] = {}
    sources: dict[str, str] = {}
    if main:
        found, sources = upstream_copy.stored(platforms[0], main, arches)
        known = {digest: (entry, remote.Located(main, path)) for digest, (entry, path) in found.items()}
    found, own = upstream_copy.stored(platforms[0], storage, arches)
    latest, latest_sources = published_packages(platforms[0], storage, signer)
    return known | found | latest, sources | own | latest_sources


def _main(project: Project, storage: Remote | None, *, keep: bool) -> Remote | None:
    """Return the main bucket, trusting the keys of both, which a snapshot of the other one, of dev mode, copies our
    final builds and upstream packages from, if any.
    """
    if not (keep and storage and (main := project.config.remote.get("main")) and main.bucket != storage.bucket):
        return None
    return next(s for s in remote.storages(project) if s.bucket == main.bucket)


def snapshot(
    platforms: list[Project],
    dest: Path,
    *,
    signer: Signer | None,
    storage: Remote | None,
    build: bool,
    dev: str | None = None,
    nocheck: bool = False,
    keep: bool = False,
    only: list[str] | None = None,
    sources: bool = True,
    build_missing: bool = True,
) -> tuple[list[tuple[Project, dict[str, str]]], dict[str, StoredFile], CheckoutState]:
    """Make the snapshot of the `platforms` in `dest`, and return them with the keys of their packages, the
    packages of `storage`, by path in the snapshot, with their paths there and SHA-256: they are not in `dest`, see
    materialize(), and the checkout it is made of, which must stay the same until what is keyed by it is made, see
    check_checkout(): it is checked at the end.

    Our packages of all the platforms are built or fetched first, until their keys stop changing, but only fetched for
    the platforms the host emulates: with `storage`, only the builds it misses and those they need, as the snapshot
    copies those it has, like the packages of its latest snapshot and of its upstream copy, whose metadata are their
    own. With `build`, the snapshot has the build repository too. Each binary must be installable alone, from the
    binaries of its architecture, checked with the metadata only. Our source packages are those of the first platform:
    those of the others, built from the same sources, differ by their build times. With a `signer`, our packages and
    the metadata of the repositories are signed, and the public key is in `dest`; with `keep` too, for dev mode, our
    packages keep the signatures of their builds instead, whose keys are in `dest`, see signer_key_file(). With `dev`,
    the identifier of the
    development builds, those of the packages whose build ID is not the main branch's are, for local snapshots, without
    `storage`, and with `nocheck`, those built skip the tests of their specs, unlike the final builds. With `only`, a
    partial snapshot: of those packages built only, and of the latest builds of the others, see partial_keys(). Without
    `sources`, the snapshot has no source packages, for an ISO. Without `build_missing`, a package neither cached nor
    in the storage fails, rather than being built, as for the platforms the host emulates.
    """
    project = platforms[0]
    start = checkout_state(project)
    fresh_dir(project, dest)
    main = _main(project, storage, keep=keep)
    assembler = _Assembler(
        project,
        dest,
        signer,
        storage,
        *(_with_copy(platforms, storage, signer, main) if storage else ({}, {})),
        keep=keep,
        with_sources=sources,
        main=main,
    )
    fetch: Fetch = "needed" if storage else "all"
    built = list(
        zip(
            platforms,
            _built_all(platforms, fetch=fetch, dev=dev, nocheck=nocheck, only=only, build_missing=build_missing),
            strict=True,
        )
    )
    checkout = start._replace(locks=_locks(project))
    for platform, keys in built:
        arch = f"{REPO}/{platform.arch}"
        assembler.add_ours(platform, keys)
        assembler.add_upstream(platform, resolution.published(platform), arch, f"{REPO}/Source", extra_rpms(platform))
        _check_installable(platform, [assembler.index(arch)])
        if build:
            assembler.add_upstream(
                platform, build_dependencies(platform), f"{BUILD}/{platform.arch}", f"{BUILD}/Source"
            )
            _check_installable(platform, [assembler.dest / arch, assembler.index(f"{BUILD}/{platform.arch}")])
    for repo in ((REPO, BUILD) if build else (REPO,)) if sources else ():
        assembler.index(f"{repo}/Source")
    if signer:
        (dest / KEY_FILE).write_text(signer.public_key())
    for fingerprint, public_key in assembler.signers.items():
        if not signer or fingerprint != signer.key:
            (dest / signer_key_file(fingerprint)).write_text(public_key)
    check_checkout(project, checkout)
    _summary(dest, built, build=build)
    return built, assembler.files(), checkout


def materialize(storage: Remote, dest: Path, files: dict[str, StoredFile], repo: str) -> None:
    """Download to `dest` the files of `repo` the storage has, `files`, as snapshot() returns them."""
    wanted = {f: stored for f, stored in files.items() if f.startswith(f"{repo}/") and not (dest / f).exists()}

    def fetch(f: str) -> None:
        _put(storage, wanted[f].path, dest / f, wanted[f].digest)

    with activity(f"downloading the files of {repo}", log=True), thread_pool(remote.REQUESTS) as pool:
        list(pool.map(fetch, wanted))
