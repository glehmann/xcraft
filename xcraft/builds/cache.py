"""The cache of the builds, by cache key: the build key, see xcraft.builds.buildid, and the release suffix, %autorev."""

from __future__ import annotations

import glob
import gzip
import json
import os
import re
import shutil
from typing import TYPE_CHECKING

from rich.markup import escape

from xcraft.buildenv import container, repodata
from xcraft.buildenv.graph import components, reachable
from xcraft.buildenv.localrepo import LocalRepo
from xcraft.buildenv.rpmsign import check_signatures, sign_rpms
from xcraft.builds import buildid, buildkey
from xcraft.display import warn
from xcraft.process import read_tail, sha256_of
from xcraft.project import INTERNAL
from xcraft.signing import KEY_FILE, dev_signer
from xcraft.storage import trees

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from xcraft.buildenv.buildlock import BuildId
    from xcraft.project import Project
    from xcraft.signing import Signer


class BuildError(RuntimeError):
    """Raised when a package cannot be built."""


def cache_keys(
    project: Project,
    autorev: dict[str, str] | None = None,
    hashes: dict[str, str] | None = None,
    ids: dict[str, BuildId] | None = None,
    inputs: buildkey.Inputs | None = None,
) -> dict[str, str]:
    """Return the cache key of each package: its build key, the same on all the architectures, then its release suffix,
    %autorev: the number of its build ID, +b<n>, and its development suffix of `autorev`, if any.

    A development build, or one built against development builds, but a reused one, has the hash of its build key and of
    the cache keys of the builds of ours it is built against rather than its build key. The `hashes` of the package
    directories and the build `ids` are computed now unless given. The lock must be prepared: see resolution.prepare().
    """
    inputs = inputs or buildkey.Inputs(project, hashes)
    ids = ids if ids is not None else buildid.compute(project, buildid.base(project), inputs=inputs)
    # of all the architectures, like the build IDs: the same keys on all of them
    deps, autorev = inputs.deps, autorev or {}
    keys: dict[str, str] = {}

    def final(name: str) -> str:
        return f"{ids[name].key}+b{ids[name].build}"

    for component in components(deps):  # the dependencies first
        outside = {dep: keys[dep] for name in component for dep in deps[name] - component}
        # final builds against final builds only, whatever the suffixes of those built against development builds
        if not component & autorev.keys() and all(key == final(dep) for dep, key in outside.items()):
            keys |= {name: final(name) for name in component}
            continue
        builds = {name: [ids[name].key, autorev.get(name, "")] for name in component}
        for name in component:
            keys[name] = f"{buildkey.development_key(builds, outside, name)}+b{ids[name].build}{builds[name][1]}"
        # but a reused build, the main branch's, built against its builds
        keys |= {name: final(name) for name in component if ids[name].accepts}
    return keys


def release_suffix(key: str) -> str:
    """Return the release suffix of a build, %autorev, from its cache `key`: what follows the hash."""
    return key[64:]


def is_dev_build(key: str) -> bool:
    """Return whether the build of the cache `key` is a development build, of suffix ~<n>.<ident>."""
    return "~" in release_suffix(key)


def signed_build_dir(project: Project, fingerprint: str, name: str, key: str) -> Path:
    """Return where the build of `name` with `key` signed by `fingerprint` is cached."""
    return project.state / "cache/builds" / fingerprint / project.arch / name / key


def cached_builds(project: Project, name: str, key: str = "*") -> list[Path]:
    """Return the cached builds of `name` with `key`, or all of them, whatever their signers, in progress included."""
    return sorted(project.state.glob(f"cache/builds/*/{project.arch}/{glob.escape(name)}/{key}"))


def cached_build(project: Project, name: str, key: str) -> Path:
    """Return where the build of `name` with `key` is cached: signed by the key of the command, or else by another, or
    where the command caches it, when none is.
    """
    own = signed_build_dir(project, project.signer.key if project.signer else "none", name, key)
    return own if own.exists() else next(iter(cached_builds(project, name, key)), own)


def signed_build(project: Project, name: str, key: str, signer: Signer) -> Path:
    """Return the cached build of `name` with `key` signed by `signer`, signing a copy of another key's if needed: a
    build is signed once by key, as signatures have a date, so that the storage has one of each.
    """
    signed = signed_build_dir(project, signer.key, name, key)
    if not signed.exists():
        if not (build := cached_build(project, name, key)).exists():
            msg = f"not built: {name}"
            raise BuildError(msg)
        work = signed.with_name(f".{key}")
        shutil.rmtree(work, ignore_errors=True)
        build_packages(build)  # whole
        shutil.copytree(build, work)  # a copy: signing changes the packages
        sign_rpms(signer, project, work / "RPMS", work / "SRPMS")
        (work / KEY_FILE).write_text(signer.public_key())
        write_build_repodata(project, work)
        write_build_manifest(project, name, key, work, signer)
        work.rename(signed)
    os.utime(signed)  # used, see xcraft clean --keep-days
    return signed


def _package_files(build: Path) -> list[Path]:
    return [p for d in ("RPMS", "SRPMS") for p in sorted((build / d).rglob("*")) if p.is_file()]


_trusted: dict[Path, tuple[tuple[object, ...], dict[str, str]]] = {}
"""The packages of the cached builds build_packages() checked, by build, with the state of their files then, checked
again when it changes."""


REPODATA = "repodata.json.gz"
"""The repository metadata of the packages of a build: the entries of createrepo_c, by SHA-256, which a publication
lists them with, copying them in the storage without downloading them, see repodata.Entry."""


def write_build_repodata(project: Project, build: Path) -> None:
    """Write the REPODATA of the packages of the cached `build`, once signed: a signature changes their metadata."""
    with project.tmp_dir("repodata") as out:
        container.run(
            project.on_host(),  # natively: the metadata does not depend on the architecture
            "repodata",
            "createrepo_c -q --general-compress-type=gz --no-database -o /out /build",
            volumes=[f"{build}:/build:ro", f"{out}:/out"],
        )
        entries = repodata.read(out) or {}
    (build / REPODATA).write_bytes(gzip.compress(json.dumps(entries, sort_keys=True).encode(), mtime=0))


def build_repodata(data: bytes) -> dict[str, repodata.Entry]:
    """Return the entries of the REPODATA `data` of a build, by SHA-256, located in the build, like RPMS/foo.rpm."""
    return {digest: (p, f, o) for digest, (p, f, o) in json.loads(gzip.decompress(data)).items()}


def write_build_manifest(project: Project, name: str, key: str, build: Path, signer: Signer) -> None:
    """Write in the cached `build` of `name` with `key` the MANIFEST of its packages and of their REPODATA, if any,
    signed by `signer`, which build_packages() checks.
    """
    metadata = [build / REPODATA] if (build / REPODATA).exists() else []
    files = {p.relative_to(build).as_posix(): sha256_of(p) for p in [*_package_files(build), *metadata]}
    (build / trees.MANIFEST).write_bytes(
        trees.signed_manifest(build_path(project, name, key, signer.key), files, signer)
    )


def build_packages(build: Path) -> dict[str, str]:
    """Return the SHA-256 of the packages of the cached `build`, by path, as its MANIFEST signed by the key of its
    directory lists them, or else raise BuildError: those cached by an older xcraft, without one, are not trusted.
    """
    fingerprint, name = build.parents[2].name, build.parent.name
    invalid = f"the cached build of {name} has no valid manifest, like those of older xcraft versions"
    try:  # unreadable, or damaged
        text, key = (build / trees.MANIFEST).read_bytes(), (build / KEY_FILE).read_text()
        files = {p.relative_to(build).as_posix(): p for p in _package_files(build)}
        state = (text, key, *((p, (stat := f.stat()).st_size, stat.st_mtime_ns) for p, f in files.items()))
    except (OSError, UnicodeDecodeError):
        raise BuildError(invalid) from None
    if (known := _trusted.get(build)) and known[0] == state:
        return dict(known[1])
    verified = trees.verified_manifest("/".join([BUILDS, *build.parts[-4:]]), text, [key])
    if not verified or fingerprint.upper() not in verified[3]:
        raise BuildError(invalid)
    listed = {p: d for p, d in verified[1].items() if p.split("/")[0] in ("RPMS", "SRPMS")}
    try:
        found = {p: sha256_of(f) for p, f in files.items()}
    except OSError:
        raise BuildError(invalid) from None
    if changed := sorted(p for p in listed.keys() | found.keys() if listed.get(p) != found.get(p)):
        msg = f"the packages of the cached build of {name} are not those of its manifest: {', '.join(changed)}"
        raise BuildError(msg)
    _trusted[build] = state, listed
    return dict(listed)


def remove_unusable_builds(project: Project, name: str, key: str) -> None:
    """Remove the cached builds of `name` with `key` that are not as their manifests list them, to fetch or build them
    again.
    """
    for build in cached_builds(project, name, key):
        try:
            build_packages(build)
        except BuildError as e:
            warn(f"{escape(str(e))}, so the build is removed, to be fetched or built again")
            shutil.rmtree(build)


def usable_build(project: Project, name: str, key: str) -> Path | None:
    """Return the cached build of `name` with `key` when it is as its manifest lists it, or else None."""
    if not (build := cached_build(project, name, key)).exists():
        return None
    try:
        build_packages(build)
    except BuildError:
        return None
    return build


def check_signed_build(project: Project, name: str, key: str, signer: Signer) -> Path:
    """Return the cached build of `name` with `key` signed by `signer`, with its packages checked against its manifest,
    before a manifest of the storage records them, which a fetch trusts.
    """
    try:
        packages = build_packages(build := signed_build_dir(project, signer.key, name, key))
    except BuildError as e:
        msg = f"{e}, so it can't be used: xcraft build replaces it"
        raise BuildError(msg) from None
    rpms = [p for p in packages if p.endswith(".rpm")]
    check_signatures(project, build, rpms, what="packages of ours", public_key=signer.public_key())
    return build


NOCHECK = "nocheck"
"""The file marking the builds without the tests of their specs, see unchecked()."""


def unchecked(project: Project, name: str, key: str) -> bool:
    """Return whether the cached build of `name` with `key` was made without the tests of its spec, which the builds
    with them make again, and which is never pushed.
    """
    return (cached_build(project, name, key) / NOCHECK).exists()


def latest_build(project: Project, name: str, evr: str) -> str | None:
    """Return the key of the latest cached build of `name` of the epoch-version-release `evr`, if any: not one in
    progress, nor of another version, like of another branch.
    """
    prefix = f"{name}-{evr.rsplit(':', maxsplit=1)[-1]}"
    builds = [
        build
        for build in cached_builds(project, name)
        if not build.name.startswith(".")
        and any(p.name.startswith((f"{prefix}+", f"{prefix}.")) for p in build.glob("SRPMS/*.src.rpm"))
    ]
    return max(builds, key=lambda build: build.stat().st_mtime).name if builds else None


BUILT_FROM = "built-from.json"
"""The file of a build made here with the hash of its package directory and the cache keys of the builds it is built
against, see triggers()."""


def triggers(project: Project, name: str, keys: dict[str, str], hashes: dict[str, str]) -> list[str]:
    """Return the packages whose change outdates the cached builds of `name` made here, by the cache `keys` and the
    `hashes` of now: those the latest build of its directory is built against with other keys, and those it is built
    against now and was not, like a package of ours replacing one of the image. None without such a build.
    """
    builds = [
        (b.stat().st_mtime, recorded)
        for b in cached_builds(project, name)
        if not b.name.startswith(".")
        and (b / BUILT_FROM).exists()
        and (recorded := json.loads((b / BUILT_FROM).read_text()))["directory"] == hashes.get(name)
    ]
    if not builds:
        return []
    against = max(builds, key=lambda b: b[0])[1]["against"]
    return sorted(dep for dep in {*against, *project.deps.get(name, ())} if keys.get(dep) != against.get(dep))


def has_normal_build(project: Project, name: str) -> bool:
    """Return whether `name` has a cached build, of any version, besides the development builds."""
    # not a build in progress, nor a development one
    return any(
        not build.name.startswith(".") and not (build / "autorev").exists() for build in cached_builds(project, name)
    )


def builds_repo(
    project: Project, keys: dict[str, str], names: Iterable[str] | None = None, *, build: str = ""
) -> LocalRepo:
    """Return the repository the builds run against, with the usable cached builds matching `keys`, of `names` only, or
    of all the packages: the one of the build of `build`, if given.
    """
    repo = LocalRepo(project, project.used("repos") / build if build else project.used("repo"), name=build)
    repo.reset()
    for name in keys if names is None else names:
        if cached := usable_build(project, name, keys[name]):
            os.utime(cached)  # used, see xcraft clean --keep-days
            repo.add(cached)
    return repo


def deps_repo(project: Project, name: str, keys: dict[str, str]) -> LocalRepo:
    """Return the repository of the build of `name`: the builds of its dependencies, with their `keys`, which its build
    root can have.
    """
    return builds_repo(project, keys, reachable(project.deps, project.deps[name]), build=name)


BUILDS = f"{INTERNAL}/builds"
"""The builds in the remote storage, a tree by signer, architecture, package and key, see build_path()."""


def build_path(project: Project, name: str, key: str, fingerprint: str) -> str:
    """Return the path of the tree of a build in the remote storage, signed by the key `fingerprint`."""
    return f"{BUILDS}/{fingerprint}/{project.arch}/{name}/{key}"


def build_signers(project: Project) -> list[str]:
    """Return the keys whose builds the remote storage gives, in order: the command's, or the developer's, then the
    `trusted_keys` of the storages.
    """
    own = project.signer or dev_signer(project)
    trusted = sorted({key for storage in project.config.remote.values() for key in storage.trusted_keys})
    return [own.key, *(k for k in trusted if k != own.key)] if own else trusted


BUILD_FILES = ["RPMS", "SRPMS", REPODATA, "build.log", "rpm-deps.json", KEY_FILE]
"""What a build is made of, in the cache and the remote storage, with the metadata of its packages and what rpm
generated for its binary packages, which a machine with the same builds of ours does not resolve again."""


def previous_duration(project: Project, name: str) -> float | None:
    """Return how long the last cached build of `name` took, if any."""
    builds = sorted(
        (b / "build.log" for b in cached_builds(project, name) if (b / "build.log").exists()),
        key=lambda log: log.stat().st_mtime,
    )
    for log in reversed(builds):
        # the build environment runs the build under `time`, which writes last
        if times := re.findall(r"^real\s+(\d+)m([\d.]+)s$", "\n".join(read_tail(log)), re.MULTILINE):
            minutes, seconds = times[-1]
            return int(minutes) * 60 + float(seconds)
    return None
