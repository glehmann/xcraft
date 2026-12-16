"""The checks of the builds against what was resolved and parsed for them, what they found, recorded in the lock, and
whether two builds are the same.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, TypeAdapter
from rich.markup import escape

from xcraft.buildenv import container, resolution
from xcraft.buildenv.buildlock import load_builds, recordable, save_builds
from xcraft.buildenv.graph import providers, reachable
from xcraft.buildenv.lock import Locked, load_lock
from xcraft.buildenv.resolution import Resolved, resolve_rpm_deps, rpm_deps_context
from xcraft.builds.cache import BuildError, cached_build, release_suffix, usable_build
from xcraft.display import warn
from xcraft.packages import dep_name, is_debug
from xcraft.process import changes, log

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from xcraft.project import Project


class _Made(BaseModel):
    """A binary package a build made, as buildenv/scripts/made.py writes it."""

    evr: str
    arch: str
    provides: list[str]
    requires: list[str]


class _BuildRoot(BaseModel):
    """The packages installed for a build, as buildenv/scripts/record.py writes them."""

    installed: dict[str, Locked]


def _unresolved(project: Project, error: str) -> str:
    """Return `error`, of a build root that cannot be resolved, naming the package of ours that provides what nothing
    does, when its spec excludes the architecture.
    """
    if match := re.match(r"nothing provides (.+?): when a package of ours does", error):
        dep = dep_name(match[1])
        for package in (p for p in project.parsed.values() if p.excluded):
            if any(dep in {b.name, *map(dep_name, b.provides)} for b in package.binaries):
                return f"nothing provides {match[1]}: {package.name} does, whose spec excludes {project.arch}"
    return error


def resolved_root(project: Project, name: str) -> Resolved:
    """Return what is resolved for the build of `name`, or raise when its build root cannot be resolved, or has upstream
    packages with the names of ours: requirements xcraft cannot see in the specs, like files or versions, would get
    those rather than our builds.
    """
    resolved = resolution.resolve(project)
    if error := resolved.errors.get(name):
        msg = f"its build root cannot be resolved: {_unresolved(project, error)}"
        raise BuildError(msg)
    owners = {binary.name: package.name for package in project.packages.values() for binary in package.binaries}
    shadowed = sorted(
        n
        for n in resolved.buildroots[name]
        if n in owners and n not in resolved.ours[name] and name not in reachable(project.spec_deps, [owners[n]])
    )
    # ours cannot replace those meeting requirements it does not: a BuildRequires would only make them conflict
    if unmet := [(n, shadows) for n in shadowed if (shadows := resolved.shadows.get(name, {}).get(n))]:
        listed = "; ".join(f"{n}, as ours, from {owners[n]}, does not meet what {'; '.join(s)}" for n, s in unmet)
        msg = f"its build root has the upstream {listed}: make ours provide it"
        raise BuildError(msg)
    if shadowed:
        listed = ", ".join(f"{n} (ours from {owners[n]})" for n in shadowed)
        msg = f"its build root has the upstream {listed}: add a BuildRequires on their name to its spec"
        raise BuildError(msg)
    return resolved


class BuildRootChangedError(BuildError):
    """Raised when what a build found in the lock changed its build root: it is built again, in the new order."""


def _check_build_root(project: Project, name: str, installed: dict[str, Locked]) -> None:
    """Raise when dnf installed, in the build root of `name`, other packages than those pinned or resolved for it: the
    pinned ones were checked when downloaded, see xcraft.buildenv.pinned.
    """
    lock, arch, resolved = load_lock(project), project.arch, resolution.resolve(project)
    ours, obsoleted = resolved.ours[name], resolved.obsoleted.get(name, [])
    pins = lock.binaries.get(arch, {})
    # but those ours replace, of their names, or obsoleting them
    upstream = [n for n in [*lock.root[arch], *lock.roots.of(arch).get(name, [])] if n not in {*ours, *obsoleted}]
    expected = {f"{n} ({pins[n].evr}.{pins[n].arch})" for n in upstream} | {f"{n} (ours)" for n in ours}
    if differences := changes(
        expected, {f"{n} ({'ours' if p.repo == 'xcraft' else f'{p.evr}.{p.arch}'})" for n, p in installed.items()}
    ):
        msg = f"its build root is not the one pinned for it: {', '.join(differences)}"
        raise BuildError(msg)


def record_dynamic(project: Project, name: str, tree: Path) -> bool:
    """Record the dynamic BuildRequires of the build of `name` in the lock, and return whether they changed."""
    path = tree / "buildrequires.txt"
    static = set(project.parsed[name].buildrequires)
    lines = path.read_text().splitlines() if path.exists() else []
    dynamic = sorted({r for r in lines if r not in static and not r.startswith("rpmlib(")})
    with project.exclusive():
        builds = load_builds(project)
        if dynamic == builds.buildrequires.of(project.arch).get(name, []):
            return False
        builds.buildrequires.record(project.arch, project.first, name, dynamic)
        save_builds(project, builds, found=True)
    resolution.prepare(project)  # for the upstream packages they need
    return True


def check_made(project: Project, name: str, tree: Path, *, suffix: str) -> None:
    """Raise when the build of `name` did not make the binary packages parsed from its spec: their names, versions,
    architectures, and the provides and requirements of the spec, the debug packages included. The release `suffix`,
    %autorev, is where Package.suffixed() puts it.
    """
    package = project.parsed[name]
    found = TypeAdapter(dict[str, _Made]).validate_json((tree / "made.json").read_bytes())
    made = {n: b for n, b in found.items() if not is_debug(n)}
    parsed = {n: b for n, b in zip(package.built_names(suffix), package.binaries, strict=True) if not is_debug(n)}
    problems = changes(set(parsed), set(made))
    for n in sorted(made.keys() & parsed.keys()):
        b, m = parsed[n], made[n]
        evr = package.suffixed(b.evr, b.evr, suffix)
        if m.arch != b.arch or m.evr != evr:
            problems.append(f"{n}-{m.evr}.{m.arch} rather than {evr}.{b.arch}")
        problems += [
            f"{n} without the {field} {', '.join(missing)}"
            for field in ("provides", "requires")
            if (
                missing := sorted(
                    {package.suffixed(c, b.evr, suffix) for c in getattr(b, field)} - set(getattr(m, field))
                )
            )
        ]
    if problems:
        msg = (
            f"the packages rpmbuild built for {project.arch} don't match those of the spec as parsed: "
            f"{'; '.join(problems)}, so the build fails"
        )
        raise BuildError(msg)


def _rpms(build: Path) -> list[Path]:
    return [p for p in (build / "RPMS").rglob("*.rpm") if not is_debug(p.name.rsplit("-", 2)[0])]


RECORDING = 2
"""The version of how xcraft records what rpm generated for a build, in its rpm-deps.json: changed with it, to record
the builds again."""


class _RpmDeps(BaseModel):
    """What rpm generated for the binary packages of a build, kept in its rpm-deps.json, see record_rpm_deps()."""

    version: int
    context: str
    base: str
    """The context without the builds of ours, see record_rpm_deps()."""
    present: list[str]
    """Our packages with builds there, which may provide what it requires."""
    ours: dict[str, str]
    """The packages of ours it resolved to, with the keys of their builds."""
    requires: dict[str, list[str]]
    """The packages they need, ours by their names in the specs too, whatever their builds."""
    provides: dict[str, list[str]]
    unresolved: list[str]
    waiting: dict[str, list[str]]
    """The binary packages waiting for builds of ours, with the capabilities only those provide."""


def _enumerate(names: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def _record_new_rpm_deps(
    project: Project, builds: dict[str, Path], supplied: dict[str, str], context: str, *, quiet: bool
) -> None:
    """Keep with the `builds` what rpm generated for their binary packages, in `context`, resolved with the builds of
    ours `supplied`, by package and cache key: those that cannot be resolved yet, shown unless `quiet`, are kept as
    unresolved, to resolve again.
    """
    current = [rpm for n, k in supplied.items() for rpm in _rpms(cached_build(project, n, k))]
    # the binary packages of the builds, by their names as built, with the release suffix, to their names in the specs
    names = {
        name: dict(
            zip(
                (package := project.parsed[name]).built_names(release_suffix(supplied[name])),
                (b.name for b in package.binaries),
                strict=True,
            )
        )
        for name in supplied
    }
    in_specs = {as_built: parsed for binaries in names.values() for as_built, parsed in binaries.items()}
    owners = {b.name: n for n in supplied for b in project.parsed[n].binaries}
    binaries = {
        name: [b for rpm in _rpms(build) if (b := rpm.name.rsplit("-", 2)[0]) in names[name]]
        for name, build in builds.items()
    }
    result = resolve_rpm_deps(project, {b: names[n][b] for n, bs in binaries.items() for b in bs}, current)
    by_capability = providers(project.packages)
    for name, build in builds.items():
        failed = sorted(set(binaries[name]) & result.errors.keys())
        waiting = {}
        for binary in failed:
            # by name, like pkgconfig(foo) of pkgconfig(foo) >= 1.0, whatever the versions provided
            missing = [dep_name(m) for m in re.findall(r"nothing provides (.+?) needed by", result.errors[binary])]
            if missing and all(by_capability.get(m, set()) - supplied.keys() for m in missing):
                waiting[names[name][binary]] = sorted(set(missing))
            elif not quiet:
                warn(f"what rpm generated for {binary} can't be recorded: {escape(result.errors[binary])}")
        resolved = [b for b in binaries[name] if b not in failed]
        requires = {
            names[name][b]: [in_specs.get(r, r) for r in result.requires[b]] for b in resolved if b in result.requires
        }
        recorded = _RpmDeps(
            version=RECORDING,
            context=context,
            base=rpm_deps_context(project, {}),
            present=sorted(supplied),
            ours={o: supplied[o] for o in sorted({owners[r] for rs in requires.values() for r in rs if r in owners})},
            requires=requires,
            provides={names[name][b]: result.provides[b] for b in resolved if b in result.provides},
            unresolved=failed,
            waiting=waiting,
        )
        project.write(build / "rpm-deps.json", recorded.model_dump_json())


def _unsuffixed(project: Project, name: str, value: str, suffix: str) -> str:
    """Return `value`, what rpm generated for a build of `name`, without its release `suffix`: at the start of %dist, or
    at the end of the release of the package defining %dist.
    """
    dist = project.parsed[name].dist
    if suffix and dist and f"{suffix}{dist}" in value:
        return value.replace(f"{suffix}{dist}", dist)
    return value.removesuffix(suffix) if suffix else value


def _rpm_deps(project: Project, build: Path) -> _RpmDeps | None:
    """Return the rpm-deps.json of `build`, of the current version of the recording, if any: not when missing,
    unreadable, or damaged, to record it again.
    """
    try:
        recorded = _RpmDeps.model_validate_json(project.read(build / "rpm-deps.json") or "")
    except (OSError, ValueError):  # ValueError: pydantic's ValidationError too
        return None
    return recorded if recorded.version == RECORDING else None


def _kept_rpm_deps(
    project: Project, build: Path, context: str, base: str, supplied: dict[str, str], *, loose: bool
) -> _RpmDeps | None:
    """Return the rpm-deps.json of `build` if it holds, or else None.

    It holds when its `context` is the current one, or else when these are the same as when it was resolved: the context
    without the builds of ours, `base`; the packages of ours with builds there, `supplied`; and the cache keys of the
    builds of ours its requirements resolved to. When `loose`, the base context is enough.
    """
    if not (recorded := _rpm_deps(project, build)):
        return None
    if recorded.context == context:
        return recorded
    if recorded.base != base:
        return None
    if loose:
        return recorded
    ours = recorded.ours.items()
    return recorded if recorded.present == sorted(supplied) and all(supplied.get(n) == k for n, k in ours) else None


def _waits(recorded: _RpmDeps, supplied: dict[str, str], providers: dict[str, set[str]]) -> bool:
    """Return whether all the binary packages `recorded` left unresolved wait for packages of ours without builds, among
    the `providers` of what they miss: resolving them again is useless until one is built.
    """
    missing = {c for cs in recorded.waiting.values() for c in cs}
    return len(recorded.waiting) == len(recorded.unresolved) and all(
        providers.get(c) and not providers[c] & supplied.keys() for c in missing
    )


def _log_waiting(records: list[_RpmDeps], providers: dict[str, set[str]]) -> None:
    """Log the binary packages of `records` waiting for builds of ours, rather than show them: they are recorded once
    those are built, with nothing to do.
    """
    if pending := {binary: missing for recorded in records for binary, missing in recorded.waiting.items()}:
        waiting = sorted(pending)
        waited = sorted({p for cs in pending.values() for c in cs for p in providers.get(c, ())})
        log.debug(
            "the dependencies rpm generated for %s are recorded once %s, which %s, %s built",
            _enumerate(waiting),
            _enumerate(waited),
            "it needs" if len(waiting) == 1 else "they need",
            "is" if len(waited) == 1 else "are",
        )


def _note_waits(project: Project, records: dict[str, _RpmDeps | None]) -> None:
    binaries = {b.name: recorded for name, recorded in records.items() for b in project.parsed[name].binaries}
    before = {b: project.waits.pop(b, None) for b in binaries}
    for binary, recorded in binaries.items():
        if recorded and (missing := recorded.waiting.get(binary)):
            project.waits[binary] = missing
    if before != {b: project.waits.get(b) for b in binaries}:
        project.refresh()


def note_kept_waits(project: Project, builds: dict[str, Path]) -> None:
    """Note the binary packages of the cached `builds`, by package, waiting for builds of ours, from what they kept,
    without resolving them again, see Project.waits.
    """
    _note_waits(project, {name: _rpm_deps(project, build) for name, build in builds.items()})


def _supplied(project: Project, keys: dict[str, str]) -> dict[str, str]:
    """Return the keys of the builds of ours there, which the requirements may resolve to."""
    return {n: k for n, k in keys.items() if usable_build(project, n, k)}


def _finder(project: Project, supplied: dict[str, str], *, loose: bool) -> Callable[[Path], _RpmDeps | None]:
    """Return the function returning what a build kept, if it holds with the builds of ours `supplied`, see
    _kept_rpm_deps().
    """
    context, base = rpm_deps_context(project, supplied), rpm_deps_context(project, {})
    return lambda build: _kept_rpm_deps(project, build, context, base, supplied, loose=loose)


def _entries(project: Project, name: str, recorded: _RpmDeps, key: str) -> list[tuple[str, str, list[str]]]:
    """Return the entries of the lock of the builds that `recorded`, what the build of `name` with `key` kept, gives:
    the field, the binary package and its values, sorted.
    """
    parsed = {b.name: b for b in project.parsed[name].binaries}
    entries: list[tuple[str, str, list[str]]] = []
    for field, found in (("requires", recorded.requires), ("provides", recorded.provides)):
        for binary, values in found.items():
            # as the specs are parsed: the lock does not depend on the numbers of the builds
            unsuffixed = [_unsuffixed(project, name, value, release_suffix(key)) for value in values]
            entries.append(
                (field, binary, sorted(recordable(parsed[binary], unsuffixed) if field == "provides" else unsuffixed))
            )
    return entries


def differing_records(project: Project, keys: dict[str, str]) -> list[str]:
    """Return the packages whose cached builds with `keys` kept what rpm generated, still holding, see _kept_rpm_deps(),
    and different from the lock of the builds, on the architecture of `project`: as record_rpm_deps() would record
    it, without resolving anything.
    """
    supplied = _supplied(project, keys)
    found = _finder(project, supplied, loose=False)
    lock = load_builds(project)
    return sorted(
        name
        for name, key in supplied.items()
        if name in project.parsed and (recorded := found(cached_build(project, name, key)))
        if any(
            values != getattr(lock, f).of(project.arch).get(b, [])
            for f, b, values in _entries(project, name, recorded, key)
        )
    )


def record_rpm_deps(
    project: Project, names: list[str], keys: dict[str, str], *, quiet: bool = False, loose: bool = False
) -> bool:
    """Record in the lock of the builds what rpm generated for the binary packages of the cached builds of `names` with
    `keys`, without their release suffixes, nor the provides of their specs, and return whether it changed.

    What a build generated is kept with it, with what its requirements are resolved with, see rpm_deps_context(), and
    used while it holds, see _kept_rpm_deps(): a new build of another package of ours resolves it again only when its
    requirements resolved to that package. So a build of ours providing what they resolved upstream is not noticed. The
    binary packages that cannot be resolved yet are shown, unless `quiet`, and resolved again each time, but those
    waiting for packages of ours without builds.

    With `loose`, what the builds kept is recorded while the base context is the same: to restore it before the build
    keys are computed, without resolving it again. The builds record it all again after them.
    """
    supplied = _supplied(project, keys)
    if not (builds := {n: cached_build(project, n, keys[n]) for n in names if n in supplied}):
        return False
    context = rpm_deps_context(project, supplied)
    by_capability = providers(project.packages)
    found = _finder(project, supplied, loose=loose)

    if new := {
        name: build
        for name, build in builds.items()
        if not (kept := found(build)) or (kept.unresolved and not _waits(kept, supplied, by_capability))
    }:
        _record_new_rpm_deps(project, new, supplied, context, quiet=quiet)
    if not quiet:
        _log_waiting([kept for build in builds.values() if (kept := found(build))], by_capability)
    _note_waits(project, {name: found(build) for name, build in builds.items()})
    # what dry runs do too, in memory only
    with project.exclusive():
        lock = load_builds(project)
        before = lock.model_dump()
        for name, recorded in {n: r for n, build in builds.items() if (r := found(build))}.items():
            for field, binary, values in _entries(project, name, recorded, keys[name]):
                getattr(lock, field).record(project.arch, project.first, binary, values)
        if lock.model_dump() == before:
            return False
        save_builds(project, lock, found=True)
    project.refresh()
    return True


def record_build(project: Project, name: str, tree: Path, *, suffix: str) -> bool:
    """Record the dynamic BuildRequires of the build of `name` in `tree`, check what it installed and made with its
    release `suffix`, and return whether the lock of the builds changed.
    """
    changed = record_dynamic(project, name, tree)
    installed = _BuildRoot.model_validate_json((tree / "buildroot.json").read_bytes()).installed
    try:
        _check_build_root(project, name, installed)
    except BuildError as e:
        if changed:
            msg = f"{e}. Its new dynamic BuildRequires are now in the lock, so it is rebuilt once they are built."
            raise BuildRootChangedError(msg) from None
        raise
    check_made(project, name, tree, suffix=suffix)
    return changed


def compare(project: Project, name: str, build: tuple[Path, str], other: tuple[Path, str]) -> list[str]:
    """Return how the builds of `name` in `build` and `other`, each with its release suffix, differ, see
    buildenv/scripts/same.py: compared in the image of the host, as they do not depend on the architecture.
    """
    with project.tmp_dir("same") as work:
        container.run(
            project.on_host(),
            "same",
            f"python3 /xcraft/same.py /work/same.json /a {build[1]} /b {other[1]}",
            volumes=[f"{build[0]}:/a:ro", f"{other[0]}:/b:ro", f"{work}:/work"],
            show=f"comparing {name} to its build {other[1]}",
        )
        return TypeAdapter(list[str]).validate_json((work / "same.json").read_bytes())


def differences(project: Project, name: str, key: str, other: str) -> list[str]:
    """Return how the cached builds of `name` with the keys `key` and `other` differ, see compare()."""
    builds = cached_build(project, name, key), cached_build(project, name, other)
    return compare(project, name, (builds[0], release_suffix(key)), (builds[1], release_suffix(other)))
