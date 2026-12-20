"""Resolve images, build roots, published repositories and ISO tools before building. For every architecture dnf
runs natively on the host's base image without installing packages. It sees locked upstream versions and a repository
derived from our specs and build records. Only prepare() updates the lock, choosing the latest common source versions.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from typing import TYPE_CHECKING

from pydantic import BaseModel
from rich.markup import escape

from xcraft import timings
from xcraft.buildenv import pinned, upstream_copy
from xcraft.buildenv.buildlock import drop_gone
from xcraft.buildenv.container import (
    BUILDENV,
    PACKAGES,
    SIDE_IMAGES,
    base_packages,
    repo_file,
    run_natively,
    source_repos,
)
from xcraft.buildenv.graph import dep_names, reachable
from xcraft.buildenv.localrepo import extra_rpms
from xcraft.buildenv.lock import (
    Locked,
    LockedError,
    Pin,
    cached_lock,
    choose_versions,
    load_lock,
    resolve_conflicts,
    save_lock,
)
from xcraft.buildenv.scripts.metadata import canonical
from xcraft.display import activity, console, warn
from xcraft.process import sha256_of, thread_pool
from xcraft.project import write_atomically
from xcraft.storage import pages, remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from xcraft.buildenv.lock import Lock
    from xcraft.project import Project, Remote
    from xcraft.signing import Signer

RESOLVER = [
    BUILDENV / name
    for name in (
        "resolve.py",
        "metadata.py",
        "candidates.py",
        "pinning.py",
        "transactions.py",
        "buildroots.py",
        "images.py",
        "generated.py",
        "published.py",
        "why.py",
    )
]
"""The files of the resolver, resolve.py and the modules it imports."""
ISO_TOOLS = ["dosfstools", "kmod", "mtools", "xorriso"]
"""The packages of the tools making the ISO, which the image does not have: kmod for the firmware of the modules of the
installer, by modinfo."""
BIOS_TOOLS = ["memtest86+", "syslinux-nonlinux"]
"""The packages of the tools of the BIOS, on x86 only."""
ISO_ARCHES = ("x86_64", "x86_64_v2", "aarch64")
"""The architectures of the ISOs, those of their boot loaders, see buildenv/scripts/iso.py."""


def iso_tools(arch: str) -> list[str]:
    """Return the packages of the tools making the ISO of `arch`."""
    return sorted([*ISO_TOOLS, *(BIOS_TOOLS if arch.startswith("x86_64") else [])])


class ResolutionError(RuntimeError):
    """Raised when the image cannot be resolved, or the upstream packages needed cannot be locked."""


class UnlockedError(ResolutionError, LockedError):
    """Raised when upstream packages are needed that the lock does not have, which --locked forbids locking."""


class Resolved(BaseModel):
    """What dnf resolved for an architecture."""

    packages: dict[str, Locked] = {}
    """The upstream binary packages of the locked source packages, in their locked versions: those dnf chose, and the
    latest of each other name."""
    image: list[str] = []
    """The upstream packages of the build environment image."""
    root: list[str] = []
    """The upstream packages of the root of the image, its chroot, where the builds run."""
    buildroots: dict[str, list[str]] = {}
    """The upstream packages of the build root of each of our packages, the root's included."""
    ours: dict[str, list[str]] = {}
    """The binary packages of ours, and the extra upstream ones, of the build root of each package."""
    obsoleted: dict[str, list[str]] = {}
    """The upstream packages of the root, or of the build root of each of our packages, that ours obsolete, like
    almalinux-release, which xcp-ng-release replaces."""
    shadows: dict[str, dict[str, list[str]]] = {}
    """For the build root of each of our packages, its upstream packages of the names of ours, with the requirements of
    the build root they meet, and ours do not, like ``device-mapper-multipath requires libdevmapper.so.1.02()(64bit)``.
    """
    errors: dict[str, str] = {}
    """Why packages of ours, the image, or its root, cannot be resolved."""
    unlocked: list[str] = []
    """The upstream source packages needed, not locked yet."""
    versions: dict[str, list[str]] = {}
    """The available versions of upstream source packages, oldest first."""
    repos: dict[str, list[str]] = {}
    """The repositories of the binary packages of the upstream source packages of `versions`."""
    requires: dict[str, list[str]] = {}
    """The packages the generated requirements of our recorded binary packages resolve to."""
    provides: dict[str, list[str]] = {}
    """The generated capabilities of our recorded binary packages that our specs or the upstream packages require."""
    runtime: list[str] = []
    """The upstream packages of the published repositories: what our packages, the extra ones, the installer and the
    repository of the ISO need."""
    tools: list[str] = []
    runtime_errors: dict[str, str] = {}
    """Why packages of the published repositories cannot be installed, by package or group."""
    tools_error: str = ""
    sign: list[str] = []
    sign_error: str = ""
    lint: list[str] = []
    lint_error: str = ""
    unsigned: list[str] = []
    """The locked binary packages of the repositories of gpgcheck = false."""
    republished: list[str] = []
    """The pinned packages the repositories have with other contents only, resolved from those: what it changes of the
    lock cannot be resolved."""
    sets: dict[str, list[str]] = {}
    """The binary packages of the repository of the ISO, iso, and of install.img."""
    why: dict[str, dict[str, list[str]]] = {}
    """By set, base, build, iso and install.img, why each package is there, as [kind, by, requirement], see
    xcraft.distribution.contents."""

    def image_packages(self) -> dict[str, Locked]:
        """Return the upstream packages of the image."""
        return {name: self.packages[name] for name in self.image}

    def images(self) -> set[str]:
        """Return the upstream packages of the image, of its root and of its side images."""
        return {*self.image, *self.root, *self.sign, *self.lint}

    def chosen(self) -> set[str]:
        """Return the upstream packages of all that was resolved, those dnf chose."""
        roots = (n for names in self.buildroots.values() for n in names)
        return {*self.images(), *roots, *self.runtime, *self.tools}


def _root_pins(project: Project) -> dict[str, Pin] | None:
    """Return the pins of the packages of the root of the image, as resolved, or None when it cannot be: those of the
    lock may be of another root, until prepare() records it.
    """
    image = _image(project)
    if "root" in image.errors or not all(n in image.packages for n in image.root):
        return None
    return {n: image.packages[n].pin() for n in image.root}


def _rpmdb_key(pins: dict[str, Pin], project: Project) -> str:
    """Return the key of the rpmdb of `pins`: its architecture, the base image, whose rpm writes it and runs resolve.py,
    and how their RPMs are checked.
    """
    checked = [
        sorted(set(_image(project).unsigned) & pins.keys()),
        {n: [r.gpgcheck, r.gpgkey, r.fingerprints] for n, r in sorted(project.config.repos.items())},
    ]
    inputs = [project.arch, {n: pin.text() for n, pin in sorted(pins.items())}, project.config.base_image, checked]
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def _rpmdb(project: Project, pins: dict[str, Pin]) -> Path:
    """Return the directory of the rpmdb of the root of the image of `pins`, made from their checked RPMs by the rpm of
    the base image of the host, natively: their headers only, without their scriptlets, for any architecture, without
    its image.
    """
    rpmdb = project.state / "cache/rpmdb" / _rpmdb_key(pins, project)
    if rpmdb.exists():
        return rpmdb
    started = time.monotonic()
    repo = pinned.repository(project, pinned=pins, unchecked=_image(project).unsigned)
    timings.record("fetching the pinned RPMs of the root", time.monotonic() - started)
    started = time.monotonic()
    work = rpmdb.with_name(f".{rpmdb.name}-{os.getpid()}")
    work.mkdir(parents=True)
    script = (
        "rpm --root /tmp/root --initdb && rpm --root /tmp/root -i --justdb --noscripts --notriggers --ignorearch"
        " /rpms/*.rpm && cp /tmp/root/usr/lib/sysimage/rpm/rpmdb.sqlite /out/"
    )
    run_natively(
        project,
        f"rpmdb-{project.arch}",
        ["bash", "-c", script],
        volumes=[f"{repo}:/rpms:ro", f"{work}:/out"],
        show=f"making the rpmdb of the root of {project.arch}",
    )
    try:
        work.rename(rpmdb)
    except OSError:  # made meanwhile, by another command
        shutil.rmtree(work)
    timings.record("making the rpmdb of the root", time.monotonic() - started)
    return rpmdb


def _run(
    project: Project, data: dict[str, object], *, show: str, rpms: Sequence[Path] = (), quiet: bool = False
) -> Resolved:
    """Return what resolve.py resolves from `data`, with the built `rpms` and the extra upstream RPMs, showing `show`
    unless `quiet`. The platforms can run it at the same time.
    """
    cache = project.state / "cache"
    paths = sorted(f"/cache/{rpm.relative_to(cache)}" for rpm in [*rpms, *extra_rpms(project)])
    data = {"rpms": paths, "record": {}, "wanted": [], "versions": [], "pins": _contents(project), **data}
    data["recorded"] = _recorded(project)
    if "base" not in data:  # by reference in the cache keys, see _cache()
        data["base"] = base_packages(project)
    with project.tmp_dir(f"resolve-{project.arch}") as work:
        (work / "input.json").write_text(json.dumps(data))
        started = time.monotonic()
        volumes = [f"{work}:/work", f"{cache}:/cache:ro"]
        if data.get("rpmdb") and (pins := _root_pins(project)):
            volumes.append(f"{_rpmdb(project, pins)}:/rpmdb:ro")
        run_natively(
            project,
            f"resolve-{project.arch}",
            ["python3", "/xcraft/resolve.py", "/work/input.json", "/work/output.json"],
            volumes=volumes,
            show=show,
            quiet=quiet,
        )
        output = json.loads((work / "output.json").read_text())
        phases = output.pop("timings", {})
        for phase, seconds in phases.items():
            timings.record(f"resolve.py: {phase}", seconds)
        # the container, starting python and dnf, and writing the output
        timings.record("resolve.py: outside its phases", time.monotonic() - started - sum(phases.values()))
        return Resolved.model_validate(output)


_resolved: dict[Path, Resolved] = {}
"""The cached resolutions read by this command, by file."""
_keys: dict[Path, tuple[Project, dict[str, object]]] = {}
"""What the cached resolutions read by this process are resolved from, by file, for _rekey()."""


def resolutions_read() -> set[Path]:
    """Return the files of the cached resolutions this process read: those of the lock as it is, once prepared."""
    return set(_resolved)


def _extra(project: Project) -> dict[str, dict[str, str]]:
    return {name: extra.model_dump() for name, extra in project.config.extra_upstream.items()}


def _pinned(project: Project) -> dict[str, str]:
    """Return the pinned upstream packages of the architecture: as the repositories had them when pinned, which may
    publish other contents of the same versions since.
    """
    return {name: pin.text() for name, pin in cached_lock(project).binaries.get(project.arch, {}).items()}


_repinned: dict[Path, frozenset[str]] = {}
"""The upstream source packages prepare() pins again, by project, resolved as the repositories are now."""


def _contents(project: Project) -> dict[str, list[str]]:
    """Return the pinned upstream packages of the architecture for resolve.py, but those pinned again."""
    pins, repinned = cached_lock(project).binaries.get(project.arch, {}), _repinned.get(project.root, frozenset())
    return {name: [pin.evr, pin.arch, pin.sha256] for name, pin in pins.items() if pin.source not in repinned}


def _recorded(project: Project) -> dict[str, object]:
    """Return the upstream packages the lock records for the architecture, for what resolve.py resolves from pinned
    packages published again.
    """
    lock, arch = cached_lock(project), project.arch
    recorded = {kind: getattr(lock, kind).get(arch, []) for kind in ("image", "root", "sign", "lint", "runtime")}
    return {**recorded, "tools": lock.iso.get(arch, []), "buildroots": lock.roots.of(arch)}


def _cache(project: Project, data: dict[str, object]) -> Path:
    """Return the cache of what resolve.py resolves from `data`, by its key: the resolver, the repositories, the request
    with the base image by reference, the extra upstream RPMs by their URLs, and the pinned packages, see also _rekey().
    The same on all the machines, for the remote storage.
    """
    inputs = [
        *(f.read_text() for f in RESOLVER),
        repo_file(project),
        data,
        project.config.base_image,
        _extra(project),
        _pinned(project),
        *([sorted(repinned)] if (repinned := _repinned.get(project.root)) else []),
    ]
    key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode())
    return project.state / "cache/resolved" / project.arch / f"{key.hexdigest()}.json"


def remote_tree(cache: Path) -> str:
    """Return the tree of the remote storage of the cached resolution `cache`."""
    return f"{remote.RESOLVED}/{cache.parent.name}/{cache.stem}"


_unreachable: set[Path] = set()
"""The projects whose remote storage failed, or which resolve from the repositories as they are, not asked again by this
command."""


def forget() -> None:
    """Forget the resolutions read, and the remote storages failing, for a new command."""
    _resolved.clear()
    _keys.clear()
    _unreachable.clear()


def _fetched(project: Project, cache: Path) -> bool:
    """Download the resolution `cache` from the remote storage, pushed by CI, and return whether it has it. A storage
    failing is warned about once, and resolving goes on without it.
    """
    if not project.config.remote or project.root in _unreachable:
        return False
    tree = cache.parent / f".{cache.stem}-{os.getpid()}"
    try:
        if found := trees.fetch_tree(project, remote_tree(cache), tree):
            (tree / cache.name).rename(cache)
    except (remote.RemoteError, OSError) as e:
        _unreachable.add(project.root)
        warn(f"the resolutions of the remote storage can't be loaded, so they aren't used: {escape(str(e))}")
        return False
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    return found


def push_resolutions(project: Project, storage: Remote, *, signer: Signer | None) -> None:
    """Upload the resolutions this process read that `storage` misses or has others of, like those resolved again here
    after a failure, see _stale().
    """
    caches = project.state / "cache/resolved"
    cache_files = {remote_tree(cache): cache for cache in sorted(resolutions_read()) if cache.is_relative_to(caches)}

    def stored(tree: str) -> str | None:
        return trees.read_manifest(storage, tree, trusted=signer).get(cache_files[tree].name)

    with activity("checking the remote storage"), thread_pool(remote.REQUESTS) as pool:
        missing = [
            t
            for t, sha in zip(cache_files, pool.map(stored, cache_files), strict=True)
            if sha != sha256_of(cache_files[t])
        ]
    for tree in missing:
        with activity("uploading the resolutions"):
            trees.upload_tree(storage, tree, cache_files[tree].parent, [cache_files[tree].name], signer=signer)
    if missing:
        with activity("making the pages of the directories"):
            pages.update_pages(project, storage, [f"{tree}/" for tree in missing])
    console.print(
        f"resolutions: {len(missing)} pushed, {len(cache_files) - len(missing)} already in the remote storage"
    )


def _cached(project: Project, data: dict[str, object], *, show: str, quiet: bool = False) -> Resolved:
    """Return what resolve.py resolves from `data`, from the cache when it was resolved before, here or by CI."""
    cache = _cache(project, data)
    if (resolved := _resolved.get(cache)) is not None:
        return resolved
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists() or _fetched(project, cache):
        resolved = Resolved.model_validate_json(cache.read_text())
    if resolved is None or _stale(resolved):
        resolved = _run(project, data, show=show, quiet=quiet)
        write_atomically(cache, resolved.model_dump_json())
    _resolved[cache], _keys[cache] = resolved, (project, data)
    os.utime(cache)  # used, see xcraft clean --keep-days
    return resolved


def _rekey(project: Project) -> None:
    """Keep the resolutions this process read under their keys with the pins of the lock as it is now, which _record()
    changed: the same inputs resolve the same, so a new process does not resolve them again.
    """
    for cache, (platform, key) in list(_keys.items()):
        if platform.root == project.root and (new := _cache(platform, key)) != cache and not new.exists():
            write_atomically(new, cache.read_text())
            _keys[new] = platform, key


def _here(cache: Path) -> bool:
    """Return whether the resolution `cache` is here, and did not fail."""
    return cache in _resolved or (cache.exists() and not _stale(Resolved.model_validate_json(cache.read_text())))


def _stale(resolved: Resolved) -> bool:
    """Return whether `resolved`, read from a cache, failed, or is of other contents than pinned: the repositories,
    which its key does not cover, may have what it missed since. Not one this process resolved.
    """
    return bool(
        resolved.errors
        or resolved.runtime_errors
        or resolved.tools_error
        or resolved.sign_error
        or resolved.lint_error
        or resolved.republished
    )


def _image_data(project: Project) -> dict[str, object]:
    config = project.config
    return {
        "arch": project.arch,
        "suffixes": config.release_suffixes,
        "sources": cached_lock(project).sources,
        "image": sorted({*config.packages, *PACKAGES}),
        "root": sorted(config.packages),
        "unchecked": sorted(name for name, repo in project.repos.items() if not repo.gpgcheck),
        "ours": [],
        "builds": {},
    }


def available_versions(project: Project, sources: list[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Return the available versions of the upstream source packages `sources`, oldest first, and the repositories of
    their binary packages.
    """
    data = {**_image_data(project), "base": [], "image": [], "root": [], "versions": sources}
    resolved = _run(project, data, show="", quiet=True)
    return resolved.versions, resolved.repos


def published_sources(project: Project, repos: dict[str, set[str]]) -> dict[str, set[str]]:
    """Return the versions of the upstream source packages of `repos` that their source repositories publish, or the
    copies of the storages have, by name, natively, for all the architectures.
    """
    with_sources = {name for name, repo in project.config.repos.items() if repo.source_baseurl}
    if not (checked := {s: names & with_sources for s, names in repos.items() if names & with_sources}):
        return {}
    copies = upstream_copy.repo_file(project, upstream_copy.SOURCE)
    copied = [line[1:-1].removesuffix("-source") for line in copies.splitlines() if line.startswith("[")]
    enabled = ",".join(f"{name}-source" for name in [*sorted(set().union(*checked.values())), *copied])
    with project.tmp_dir("sources") as work:
        run_natively(
            project,
            "sources",
            [
                "bash",
                "-c",
                (
                    f"dnf -q repoquery --disablerepo='*' --enablerepo={enabled} --arch=src "
                    f"--qf '%{{name}}-%{{version}}-%{{release}}.src.rpm' {' '.join(sorted(checked))} > /work/sources"
                ),
            ],
            volumes=[f"{work}:/work"],
            show="looking for the published source packages",
            repos={**source_repos(project.config.repos), "xcraft-upstream-sources.repo": copies},
            quiet=True,
        )
        published: dict[str, set[str]] = {s: set() for s in checked}
        for srpm in (work / "sources").read_text().split():
            name, vr = canonical(srpm, project.config.release_suffixes)
            published.setdefault(name, set()).add(vr)
        return published


def latest_versions(project: Project, sources: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Return the versions to lock of `sources`, see choose_versions(), looked for on all the architectures at the same
    time, then on the host, and those held back: the latest versions whose source packages their source repositories do
    not publish.
    """
    platforms = project.all_platforms()
    show = f"looking for the versions of the upstream packages of {', '.join(p.arch for p in platforms)}"
    with activity(show):
        with thread_pool(len(platforms)) as pool:
            found = dict(
                zip(
                    [p.arch for p in platforms],
                    pool.map(lambda p: available_versions(p, sources), platforms),
                    strict=True,
                )
            )
        # those of the image of the host, which parses the specs, when it is none of the project's
        others = [source for source in sources if not any(source in versions for versions, _ in found.values())]
        if others and (native := project.on_host()).arch not in found:
            found[native.arch] = available_versions(native, others)
        repos: dict[str, set[str]] = {}
        for _, by_source in found.values():
            for source, names in by_source.items():
                repos.setdefault(source, set()).update(names)
        published = published_sources(project, repos)
    latest = choose_versions({arch: versions for arch, (versions, _) in found.items()})
    chosen = choose_versions(
        {
            arch: {s: [v for v in vs if s not in published or v in published[s]] for s, vs in versions.items()}
            for arch, (versions, _) in found.items()
        }
    )
    return chosen, {s: v for s, v in latest.items() if chosen.get(s) != v}


def lock_sources(project: Project, sources: list[str]) -> None:
    """Lock `sources` in the latest version all the architectures have, holding the project exclusively: commands only
    reading the project, like xcraft status, may need to.
    """
    if project.frozen:
        msg = f"upstream packages aren't locked, but --locked forbids locking them: {', '.join(sorted(sources))}"
        raise UnlockedError(msg)
    chosen, held = latest_versions(project, sources)
    if unpublished := sorted(set(held) - chosen.keys()):
        msg = "no version of the source RPM of these upstream packages is published: "
        raise ResolutionError(msg + ", ".join(f"{s} {held[s]}" for s in unpublished))
    if missing := sorted(set(sources) - chosen.keys()):
        msg = f"these upstream source packages aren't found on any architecture: {', '.join(missing)}"
        raise ResolutionError(msg)
    with project.exclusive():
        lock = load_lock(project)
        # those locked meanwhile, by another command, keep their versions
        lock.sources |= {source: version for source, version in chosen.items() if source not in lock.sources}
        save_lock(project, lock)
    project.refresh()


def _locked(resolved: Resolved) -> Resolved:
    if resolved.unlocked:
        msg = f"these upstream source packages aren't locked yet: {', '.join(resolved.unlocked)}"
        raise ResolutionError(msg)
    return resolved


def _image_request(project: Project) -> dict[str, object]:
    # with the packages of the side images, over it
    return {**_image_data(project), **SIDE_IMAGES}


def _image(project: Project) -> Resolved:
    return _cached(project, _image_request(project), show=f"resolving the image of {project.arch}")


def resolve_image(project: Project) -> Resolved:
    """Return the packages of the build environment image and the locked upstream packages, or raise when the lock
    misses some: prepare() it first.
    """
    resolved = _locked(_image(project))
    for what in ("image", "root"):
        if error := resolved.errors.get(what):
            msg = f"the build environment {what} cannot be resolved for {project.arch}: {error}"
            raise ResolutionError(msg)
    return resolved


def write_packages(project: Project, path: Path) -> None:
    """Write to `path` the upstream packages dnf may choose from for the architecture of `project`, as specls reads
    them, see scripts/packages.py: again only when the lock, the repositories or the script changed, as told by its key,
    in `path`.key.
    """
    data = {**_image_data(project), "rpms": [], "pins": _contents(project)}
    inputs = [*(f.read_text() for f in [*RESOLVER, BUILDENV / "packages.py"]), repo_file(project), data]
    key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    if (stamp := path.with_name(f"{path.name}.key")).exists() and stamp.read_text() == key:
        return
    with project.tmp_dir(f"packages-{project.arch}") as work:
        (work / "input.json").write_text(json.dumps(data))
        run_natively(
            project,
            f"packages-{project.arch}",
            ["python3", "/xcraft/packages.py", "/work/input.json", "/work/packages"],
            volumes=[f"{work}:/work"],
            show=f"listing the upstream packages of {project.arch}",
            quiet=True,
        )
        (work / "packages").replace(path)  # at once, for specls to read it whole
    write_atomically(stamp, key)


def _ours(project: Project) -> list[dict[str, object]]:
    return [
        {**binary.model_dump(), "package": name}
        for name, package in sorted(project.packages.items())
        for binary in package.binaries
    ]


def _roots_data(project: Project) -> dict[str, object]:
    packages, deps = project.packages, project.spec_deps
    builds = {
        name: {
            "buildrequires": package.buildrequires,
            # those of the spec, which build.sh installs first, then the dynamic ones too
            "allowed": sorted(b.name for dep in reachable(deps, deps[name]) for b in packages[dep].binaries),
        }
        for name, package in sorted(packages.items())
    }
    config = project.config
    # the ISOs are made for some architectures only, those of their boot loaders
    iso = config.iso.installer and project.arch in ISO_ARCHES
    runtime = {
        "extra": config.publish.extra,
        "installer": config.iso.installer,
        "iso": config.iso.packages if iso else [],
        "tools": iso_tools(project.arch) if iso else [],
    }
    pins = _root_pins(project)
    rpmdb = _rpmdb_key(pins, project) if pins else None  # by reference, see _rpmdb()
    return {**_image_data(project), "ours": _ours(project), "builds": builds, "runtime": runtime, "rpmdb": rpmdb}


def _roots(project: Project) -> Resolved:
    return _cached(
        project, _roots_data(project), show=f"resolving the build roots of {project.arch}, and what is published"
    )


def _together(platforms: list[Project], request: Callable[[Project], dict[str, object]], what: str) -> None:
    """Resolve the `request` of the `platforms` not cached yet at the same time, each in its own container, under one
    activity: they take as long as one of them. A single one is left to its own activity.
    """
    data = {p.arch: request(p) for p in platforms}  # parsing the specs for the build roots, which shows its activity
    pending = [p for p in platforms if not _here(_cache(p, data[p.arch]))]
    if len(pending) < 2:  # noqa: PLR2004, a single one
        return
    show = what.format(", ".join(p.arch for p in pending))
    with activity(show), thread_pool(len(pending)) as pool:
        list(pool.map(lambda p: _cached(p, data[p.arch], show=show, quiet=True), pending))


def resolve(project: Project) -> Resolved:
    """Return the build environment image and the build roots, or raise when the lock misses upstream source packages:
    prepare() it first.
    """
    resolve_image(project)
    return _locked(_roots(project))


def _locking(project: Project, resolve: Callable[[Project], Resolved]) -> None:
    for _ in (1, 2, 3):
        if not (resolved := resolve(project)).unlocked:
            return
        lock_sources(project, resolved.unlocked)
    msg = f"upstream source packages are needed, but they are locked in versions that {project.arch} doesn't have: "
    raise ResolutionError(msg + ", ".join(resolved.unlocked))


_expired: set[Path] = set()
"""The projects whose metadata this process expired."""


def expire_metadata(project: Project) -> None:
    """Expire the metadata of the repositories of all the platforms at the same time, once by process."""
    if project.root in _expired:
        return
    platforms = project.all_platforms()
    cmd = ["dnf", "-q", "clean", "expire-cache"]
    with activity("forgetting the metadata"), thread_pool(len(platforms)) as pool:
        list(pool.map(lambda p: run_natively(p, f"expire-{p.arch}", cmd, volumes=[], show="", quiet=True), platforms))
    _expired.add(project.root)


def _forget(project: Project) -> None:
    """Forget what was resolved, and the metadata, to resolve from the repositories as they are rather than from the
    remote storage, until the end of the command.
    """
    _resolved.clear()
    _keys.clear()
    _unreachable.add(project.root)
    shutil.rmtree(project.state / "cache/resolved", ignore_errors=True)
    expire_metadata(project)


def _saved(project: Project, record: Callable[[Lock, Lock], None]) -> None:
    """Change the lock as `record` does, on a copy, saved only when no other command changed it meanwhile: changed again
    from the new one otherwise.
    """
    for _ in range(3):
        recorded = load_lock(project)
        lock = recorded.model_copy(deep=True)
        record(recorded, lock)
        if lock == recorded:
            return
        with project.exclusive():
            if load_lock(project) == recorded:
                save_lock(project, lock)
                return
    msg = "other xcraft commands keep changing the lock. Run again once they are done."
    raise ResolutionError(msg)


def _pins(
    arch: str, recorded: Lock, resolutions: list[Resolved], names: set[str], repin: frozenset[str]
) -> dict[str, Pin]:
    """Return the pinned binary packages `names` of `arch` in the `resolutions`: those of the `recorded` lock, whatever
    the repositories have now, but those of `repin` and the new ones. Raise when a pinned package is resolved in another
    version or architecture: only an update pins it again.
    """
    resolved: dict[str, Pin] = {}
    for resolution in resolutions:
        for name in resolution.chosen() & resolution.packages.keys():
            if resolved.setdefault(name, pin := resolution.packages[name].pin()) != pin:
                msg = (
                    f"{name} is resolved for {arch} as {resolved[name].text()} by one resolution, and as {pin.text()} "
                    "by another, so it can't be pinned"
                )
                raise ResolutionError(msg)
    for resolution in resolutions:  # for those the lock keeps from before, which nothing resolved chose
        resolved = {name: p.pin() for name, p in resolution.packages.items()} | resolved
    pins = {}
    for name in sorted(names):
        old, new = recorded.binaries.get(arch, {}).get(name), resolved.get(name)
        if old and old.source not in repin:
            if new and (old.evr, old.arch, old.source) != (new.evr, new.arch, new.source):
                msg = (
                    f"{name} is pinned for {arch} as {old.text()}, but resolved as {new.text()}: xcraft lock --update "
                    f"{old.source} pins it again"
                )
                raise ResolutionError(msg)
            pins[name] = old
        elif new:
            pins[name] = new
        else:
            msg = f"{name} is neither pinned nor resolved for {arch}"
            raise ResolutionError(msg)
    return pins


def _record_unsigned(arch: str, recorded: Lock, lock: Lock, resolutions: list[Resolved]) -> None:
    """Record the pinned binary packages of `arch` of the repositories whose packages are not signed in the `lock`: as
    the `resolutions` find them, or else as `recorded`.
    """
    known = {name for r in resolutions for name in r.packages}
    unsigned = {name for r in resolutions for name in r.unsigned}
    kept = set(recorded.unsigned.get(arch, [])) - known
    if names := sorted((unsigned | kept) & lock.binaries[arch].keys()):
        lock.unsigned[arch] = names
    else:
        lock.unsigned.pop(arch, None)


def _record_image(platform: Project, lock: Lock) -> Resolved:
    """Record the upstream binary packages of the image of the `platform` in the `lock`, and return its resolution:
    without build roots for the host's.
    """
    image = resolve_image(platform)
    for kind in SIDE_IMAGES:
        if error := getattr(image, f"{kind}_error"):
            msg = f"the {kind} image cannot be resolved for {platform.arch}: {error}"
            raise ResolutionError(msg)
        getattr(lock, kind)[platform.arch] = getattr(image, kind)
    lock.image[platform.arch] = sorted(image.image)
    lock.root[platform.arch] = sorted(image.root)
    if platform.arch not in {p.arch for p in platform.all_platforms()}:
        lock.roots.record_none(platform.arch)
    return image


def _record_images(platforms: list[Project], recorded: Lock, lock: Lock, repin: frozenset[str]) -> None:
    """Record the pinned upstream binary packages of the images of the `platforms` in the `lock`, with those the
    `recorded` lock pins for the build roots.
    """
    for platform in platforms:
        image = _record_image(platform, lock)
        pinned = _pins(platform.arch, recorded, [image], image.images(), repin)
        lock.binaries[platform.arch] = {**recorded.binaries.get(platform.arch, {}), **pinned}
        _record_unsigned(platform.arch, recorded, lock, [image])


def _record(project: Project, repin: frozenset[str] = frozenset()) -> None:
    """Record the pinned upstream binary packages of all the architectures in the lock, and what the builds found for
    the packages of the project in the lock of the builds.
    """
    platforms = project.all_platforms()

    def record(recorded: Lock, lock: Lock) -> None:
        lock.image, lock.root, lock.binaries, lock.runtime, lock.iso, lock.sign, lock.lint, lock.unsigned = (
            {} for _ in range(8)
        )
        lock.roots.keep({*project.package_dirs})
        lock.roots.arches = {}
        for platform in platforms:
            arch = platform.arch
            image, roots = _record_image(platform, lock), _locked(_roots(platform))
            base = set(image.root)
            for name in sorted(project.package_dirs):
                # what the lock has for those that cannot be resolved, until they can
                if name in roots.errors:
                    values = recorded.roots.of(arch).get(name, [])
                else:
                    values = sorted(set(roots.buildroots.get(name, [])) - base)
                lock.roots.record(arch, project.first, name, values)
            names = image.images().union(*lock.roots.of(arch).values())
            runtime = recorded.runtime.get(arch) if roots.runtime_errors else roots.runtime
            tools = recorded.iso.get(arch) if roots.tools_error else roots.tools
            if runtime:
                lock.runtime[arch] = runtime
                names.update(runtime)
            if tools:
                lock.iso[arch] = tools
                names.update(tools)
            lock.binaries[arch] = _pins(arch, recorded, [image, roots], names, repin)
            _record_unsigned(arch, recorded, lock, [image, roots])
        if (native := project.on_host()).arch not in lock.image:  # the image parsing the specs, see prepare()
            image = _record_image(native, lock)
            lock.binaries[native.arch] = _pins(native.arch, recorded, [image], image.images(), repin)
            _record_unsigned(native.arch, recorded, lock, [image])
        # those of no pin left, like those of a package published no more, in their latest version when needed again
        used = {pin.source for pins in lock.binaries.values() for pin in pins.values()}
        lock.sources = {source: version for source, version in lock.sources.items() if source in used}

    _saved(project, record)


def _prepare(project: Project, repinned: frozenset[str], *, roots: bool) -> None:
    if resolve_conflicts(project):
        project.refresh()
    native = project.on_host()
    images = [native] if native == project else [native, project]
    platforms = list({p.arch: p for p in [*images, *(project.all_platforms() if roots else [])]}.values())
    _together(platforms, _image_request, "resolving the images of {}")
    for platform in images:
        _locking(platform, _image)
    # pinned, for the images to be built: the one of the host parses the specs, which the build roots need
    _saved(project, lambda recorded, lock: _record_images(images, recorded, lock, repinned))
    if roots:
        # once the image of the host is pinned, which parses the specs, and before resolving the build roots, which
        # need what the builds of the conflicts recorded, which it restores
        drop_gone(project)
        project.refresh()
        for platform in project.all_platforms():
            _locking(platform, _image)
        _together(project.all_platforms(), _roots_data, "resolving the build roots of {}, and what is published")
        for platform in project.all_platforms():
            _locking(platform, _roots)
        _record(project, repinned)


def prepare(project: Project, *, roots: bool = True, repin: set[str] | None = None) -> None:
    """Lock the target and host images. With `roots`, record all architectures, including publication and ISO inputs:
    the build keys cover them all. Refresh binary pins for `repin` from the current repositories.
    """
    repinned = frozenset(repin or ())
    if repinned:
        _forget(project)
        _repinned[project.root] = repinned
    try:
        _prepare(project, repinned, roots=roots)
    finally:
        if repinned:
            del _repinned[project.root]
    if roots:
        _rekey(project)
    project.refresh()  # for the build roots recorded


def published(project: Project) -> list[str]:
    """Return the upstream packages of the published repositories, which prepare() pinned, or raise when some cannot be
    installed.
    """
    if errors := resolve(project).runtime_errors:
        for name, error in sorted(errors.items()):
            console.print(f"[red]✗[/] {escape(f'{name}: {error}')}")
        msg = f"cannot install, on {project.arch}: {', '.join(sorted(errors))}"
        raise ResolutionError(msg)
    return cached_lock(project).runtime.get(project.arch, [])


def _wanted(project: Project) -> list[str]:
    """Return the capabilities our specs require, whose providers the resolution of what rpm generated records."""
    return sorted({n for p in project.parsed.values() if not p.excluded for r in p.requirements for n in dep_names(r)})


def resolve_rpm_deps(project: Project, names: dict[str, str], rpms: list[Path]) -> Resolved:
    """Return the packages the requirements generated by rpm of our binary packages `names` resolve to, and their
    generated capabilities that our specs or the upstream packages require, from the built `rpms`. The `names` map the
    names in the specs to the names as built, which differ when they include the release.
    """
    parsed = {b.name: b for package in project.parsed.values() for b in package.binaries}
    data = {
        **_image_data(project),
        "record": {
            built: {"requires": parsed[name].requires, "provides": parsed[name].provides}
            for built, name in names.items()
        },
        "wanted": _wanted(project),
        "replacing": _replacing(project),
    }
    return _run(project, data, show="finding the dependencies rpm added to the builds", rpms=rpms)


def _replacing(project: Project) -> list[str]:
    """Return the names of our binary packages, which replace the upstream packages of the same names."""
    return sorted({b.name for p in project.parsed.values() if not p.excluded for b in p.binaries})


def rpm_deps_context(project: Project, builds: dict[str, str]) -> str:
    """Return the hash of what resolve_rpm_deps() resolves with, but the binary packages it records: the resolver, the
    repositories, the request, the pinned packages, the base image by digest, the capabilities our specs require, the
    names of our binary packages, the extra upstream RPMs, and the `builds` of ours it gets.
    """
    config = project.config
    inputs = [
        *(f.read_text() for f in RESOLVER), repo_file(project), project.arch, config.release_suffixes,
        cached_lock(project).sources, _pinned(project), config.base_image, sorted({*config.packages, *PACKAGES}),
        _wanted(project), _replacing(project), _extra(project), builds,
    ]  # fmt: skip
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _pin_sources(lock: Lock) -> dict[str, set[str]]:
    sources: dict[str, set[str]] = {}
    for pins in lock.binaries.values():
        for name, pin in pins.items():
            sources.setdefault(name, set()).add(pin.source)
    return sources


def upstream_sources(project: Project, names: list[str]) -> list[str]:
    """Return the locked upstream source packages of `names`, binary or source: the binary ones as pinned, or else as
    the repositories have them.
    """
    lock = load_lock(project)
    platforms = project.all_platforms() if set(names) - lock.sources.keys() - _pin_sources(lock).keys() else []
    for platform in platforms:
        prepare(platform, roots=False)
    lock = load_lock(project)  # with the sources prepare() locked
    found = {n: {p.source} for platform in platforms for n, p in resolve_image(platform).packages.items()}
    found |= _pin_sources(lock) | {source: {source} for source in lock.sources}
    if unknown := sorted(n for n in names if n not in found):
        msg = f"these packages aren't locked: {', '.join(unknown)}"
        raise ResolutionError(msg)
    return sorted({source for n in names for source in found[n]})
