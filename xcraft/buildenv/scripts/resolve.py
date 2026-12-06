"""Write as JSON the build environment image and the build roots of an architecture, resolved from the lock.

Run as root, natively, with the dnf python API, for any architecture: ``resolve.py <input> <output>``, with the
repositories of the architecture in /etc/yum.repos.d/, and the rpmdb of the root of the image in /rpmdb/, for the build
roots. Nothing is installed: dnf only resolves, against the metadata of the repositories, with the upstream packages of
the locked versions of their sources only, and a repository of our binary packages, written from their specs; the build
roots on the root, installed, the last.

The input has:
- ``arch``, ``suffixes``, the release suffixes of the rebuilds for an architecture, ``sources``, the locked version of
  each upstream source package, ``pins``, the version, architecture and SHA-256 of the pinned binary packages, the only
  ones of their names, versions and architectures resolved when a repository has them, ``unchecked``, the repositories
  whose packages are not signed, ``base``, the packages of the base image, ``image``, the packages installed over them,
  ``root``, those of the build root of the image, its chroot, and ``rpms``, the paths of binary packages of ours, built,
  and of extra upstream ones;
- ``ours``, our binary packages, and ``builds``, for each package of ours, its ``buildrequires`` and the ``allowed``
  binary packages of ours, of its dependencies, to resolve its build root, on the rpmdb of the root, see
  resolution._rpmdb();
- ``record``, for built binary packages of ours, the ``requires`` and ``provides`` their specs declare, and ``wanted``,
  the capabilities our specs require, to resolve what rpm generated for them;
- ``versions``, upstream source packages to give the available versions of;
- ``runtime``, with ours, what the published repositories need: the ``extra`` upstream packages published, the
  ``installer``'s, the ``iso`` packages of the repository of the ISO, and the ``tools`` making the ISO;
- ``sign`` and ``lint``, the packages of the side images, the signing and lint images, installed on the image.

The output has the locked binary ``packages``, those of them the ``unchecked`` repositories have, ``unsigned``, the
``image``, the ``root``, the upstream ``buildroots``, on the root, and the ``ours`` binary packages of each build root,
the ``requires`` and
``provides`` of the recorded binary packages, the ``errors``, by package, ``image`` for the image, the upstream packages
of the ``runtime``, with its ``runtime_errors``, and of the ``tools``, besides the image's, with their ``tools_error``,
those of ``sign`` and ``lint`` likewise, with their ``sign_error`` and ``lint_error``, the ``unlocked`` source
packages needed, the ``versions`` of those and of the given ones, oldest first, with the ``repos`` of their binary
packages, the packages of the ``sets`` of the ISO, ``iso`` and ``install.img``, and ``why`` each package is in each
set, see _why(), and the seconds of its phases, its ``timings``, for xcraft.timings.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import dnf
import hawkey
import transactions  # next to it, in /xcraft, like those below
from candidates import Candidates
from metadata import OURS
from pinning import Pinning

if TYPE_CHECKING:
    from dnf.package import Package
    from dnf.query import Query

CCACHE_COMPILERS = ["gcc", "clang"]
"""The compilers ccache wraps, which the build roots having them get ccache with, see build.sh: g++ needs gcc, and
clang++ is clang's."""


def _providers(query: Query, dep: str) -> list[Package]:
    """Return the packages of `query` providing `dep`: by name, capability, or file; none of rpmlib, nor for a rich
    dependency, which is not walked.
    """
    if dep.startswith("rpmlib("):
        return []
    try:
        found = query.filter(name=dep) or query.filter(provides=dep)
        return list(found or (query.filter(file=dep) if dep.startswith("/") else []))
    except hawkey.Exception:
        return []


def _installed(
    candidates: Candidates, pinning: Pinning, wanted: list[str], what: str, errors: dict[str, str]
) -> list[Package]:
    """Return the packages installing the `wanted` ones on an empty system, without weak dependencies and without
    ours, with why they cannot be in `errors`, under `what`.
    """
    sack = candidates.base.sack
    ours = sack.query().filter(reponame=OURS)
    sack.add_excludes(ours)
    try:
        if missing := sorted({n for n in wanted if n not in candidates.binaries}):
            errors[what] = f"not in the repositories, in the locked version: {', '.join(missing)}"
            return []
        installed = transactions.installed(candidates, [candidates.binaries[n] for n in wanted], [], weak=False)
        pinning.need(installed)
    except dnf.exceptions.Error as e:
        errors[what] = str(e)
        return []
    finally:
        sack.remove_excludes(ours)
    pinning.choose(installed)
    return installed


def _image(candidates: Candidates, pinning: Pinning, data: dict, errors: dict[str, str]) -> list[Package]:
    """Return the packages of the image, like the Containerfile installs them: without weak dependencies, and without
    ours, with those of the base image, as the check of the image allows pinned packages only.
    """
    return _installed(candidates, pinning, [*data["image"], *data["base"]], "image", errors)


def _root(candidates: Candidates, pinning: Pinning, data: dict, errors: dict[str, str]) -> list[Package]:
    """Return the packages of the build root of the image, like the Containerfile installs them in /buildroot: alone,
    without those of the base image, without weak dependencies, and without ours.
    """
    return _installed(candidates, pinning, data["root"], "root", errors)


def _buildroot(
    candidates: Candidates, pinning: Pinning, root: list[Package], build: dict, swappable: set[str]
) -> tuple[list[Package], set[str]]:
    """Return the build root of the `build` of a package of ours, on the `root` of the image, installed, see
    transactions.load_root(), like build.sh, with ours rather than the upstream packages of their names, of the root
    or of the build root, but those of ours not `swappable`, which need the package; and the upstream packages of the
    build root ours replaced.
    """

    def installed(packages: list[Package], deps: list[str], allowed: set[str]) -> list[Package]:
        pinning.need(installed := transactions.installed_on_root(candidates, packages, deps, allowed))
        return installed

    allowed = set(build["allowed"])
    # those of ours replacing the root's, like kernel-headers, in the builds of the packages needing them
    packages = [candidates.ours[p.name] for p in root if p.name in allowed]
    deps, swapped, kept = list(build["buildrequires"]), set(), set()
    root = installed(packages, deps, allowed)
    while True:
        # like build.sh, ccache with the compilers it wraps
        if {p.name for p in root} & set(CCACHE_COMPILERS) and "ccache" not in deps:
            deps.append("ccache")
            root = installed(packages, deps, allowed)
            continue
        # those of ours replacing the upstream ones the build root comes with, like kernel-headers with gcc
        if not (new := {p.name for p in root if p.reponame not in OURS and p.name in swappable} - allowed - kept):
            return root, swapped
        more = [*packages, *(candidates.ours[n] for n in sorted(new))]
        replaced = [p for p in root if p.name in new]
        try:
            root = installed(more, deps, allowed | new)
        except dnf.exceptions.Error:
            # those ours cannot replace yet, like for a file they are not known to have: see checks.resolved_root()
            kept |= new
            continue
        pinning.choose(replaced)  # pinned too
        allowed, swapped, packages = allowed | new, swapped | new, more


def _runtime(
    candidates: Candidates,
    pinning: Pinning,
    extra: list[str],
    installer: list[str],
    iso: list[str],
    errors: dict[str, str],
) -> tuple[list[str], dict[str, tuple[list[Package], list[str]]]]:
    """Return the upstream packages our binary packages, the extra upstream RPMs, and the `extra` upstream packages
    need, each resolved alone, on an empty system, without weak dependencies, as some of ours conflict with others,
    and the packages of the `installer`, and those of the `iso` repository, each together: some only need others
    along with another, like (libsss_sudo if sudo); and the packages of each group resolved, with its packages, by
    its name: the package, install.img or ISO.
    """
    # like dnf install, ours rather than upstream ones
    packages = {**candidates.binaries, **candidates.ours, **candidates.built}
    roots = [n for n in {*candidates.ours, *candidates.built} if not n.endswith(("-debuginfo", "-debugsource"))]
    groups = [
        *((n, [n]) for n in sorted({*roots, *extra})),
        *((name, group) for name, group in (("install.img", installer), ("ISO", iso)) if group),
    ]
    needed, resolved = set(), {}
    for name, group in groups:
        try:
            installed = transactions.installed(
                candidates, [packages[n] for n in group if n in packages], [n for n in group if n not in packages],
                weak=False,
            )  # fmt: skip
            pinning.need(installed)
            needed |= {p.name for p in installed if p.reponame not in OURS}
            pinning.choose(installed)
            resolved[name] = (installed, group)
        except dnf.exceptions.Error as e:
            errors[name] = str(e)
    return sorted(needed), resolved


def _why(
    candidates: Candidates, packages: list[Package], roots: list[tuple[str, str, list[str]]], *, weak: bool
) -> dict[str, list[str]]:
    """Return why each of the `packages` is there, by name, as [kind, by, requirement]: by a breadth-first walk from
    the `roots`, of their kind, like ours, extra or image, or buildrequires by a package of ours, and of their
    requirements, then of the requirements of the packages reached, kind requires, by their names, and with `weak`, of
    their recommendations, kind recommends, to their providers among the `packages`. The first way found only: those
    required by several get one.
    """
    query = candidates.base.sack.query().filterm(pkg=packages)
    found: dict[str, list[str]] = {}
    reached: list[Package] = []

    providers: dict[str, list[Package]] = {}  # by dependency, which many packages share, like libc.so.6()(64bit)

    def reach(dep: str, how: list[str]) -> None:
        if dep not in providers:
            providers[dep] = _providers(query, dep)
        for p in providers[dep]:
            if p.name not in found:
                found[p.name] = how
                reached.append(p)

    for kind, by, deps in roots:
        for dep in deps:
            reach(dep, [kind, by, dep])
    for p in reached:  # growing as it goes: breadth-first
        for kind, deps in (("requires", p.requires), ("recommends", p.recommends if weak else [])):
            for dep in map(str, deps):
                reach(dep, [kind, p.name, dep])
    return found


def _installed_with(
    candidates: Candidates, pinning: Pinning, image: list[Package], tools: list[str]
) -> tuple[list[str], str]:
    """Return the upstream packages installed with the `tools` on the `image`, without weak dependencies, but the
    image's, or why they cannot be.
    """
    sack, binaries = candidates.base.sack, candidates.binaries
    ours = sack.query().filter(reponame=OURS)
    sack.add_excludes(ours)
    try:
        packages = [binaries[n] for n in tools if n in binaries]
        installed = transactions.installed(
            candidates, packages, [n for n in tools if n not in binaries], weak=False, on=image
        )
        pinning.need(installed)
    except dnf.exceptions.Error as e:
        return [], str(e)
    finally:
        sack.remove_excludes(ours)
    pinning.choose(installed)
    return sorted({p.name for p in installed} - {p.name for p in image}), ""


def _generated(
    candidates: Candidates, pinning: Pinning, root: list[Package], name: str, declared: dict, wanted: list[str]
) -> tuple[list[str], list[str]]:
    """Return the packages the generated requirements of the built package `name` resolve to, on the `root`, with its
    packages too, which the published repositories need, and its generated capabilities and files the specs require,
    the `wanted` ones, but those it `declared`.
    """
    built = candidates.built[name]
    installed = transactions.installed(candidates, [built], [], weak=False, on=root)
    pinning.need(installed)
    others = candidates.base.sack.query().filter(pkg=installed).filter(name__neq=name)
    generated = [r for r in built.requires if str(r) not in declared["requires"]]
    return (
        sorted({p.name for r in generated for p in others.filter(provides=r) or others.filter(file=str(r))}),
        # and the files, which the metadata of ours, from the specs, does not have
        sorted(
            {str(p) for p in built.provides if str(p).split(" ", 1)[0] in wanted} - set(declared["provides"])
            | set(wanted) & set(built.files)
        ),
    )


def _why_build(
    candidates: Candidates, data: dict, root: list[Package], roots: dict[str, list[Package]]
) -> dict[str, dict]:
    """Return why each package of the `root` of the image and of the build `roots`, by package of ours, is there, as
    the set build.
    """
    packages = {p.name: p for p in [*root, *(p for build in roots.values() for p in build)]}
    starts = [("root", "", [p.name for p in root])]
    starts += [("buildrequires", name, data["builds"][name]["buildrequires"]) for name in sorted(roots)]
    return {"build": _why(candidates, list(packages.values()), starts, weak=True)}


def _published_sets(
    candidates: Candidates, groups: dict[str, tuple[list[Package], list[str]]], extra: list[str]
) -> tuple[dict[str, list[str]], dict[str, dict]]:
    """Return the packages of the sets of the ISO, from the `groups` of the runtime, and why each package of the
    published sets is there: base, of all the groups, of ours, the `extra` upstream packages, and of the ISO, and iso
    and install.img.
    """
    kinds = {"ISO": ("iso", "iso"), "install.img": ("install.img", "installer")}
    published = {p.name: p for packages, _ in groups.values() for p in packages}
    starts = [
        (kinds[g][1] if g in kinds else "extra" if g in extra else "ours", "", group)
        for g, (_, group) in groups.items()
    ]
    why = {"base": _why(candidates, list(published.values()), starts, weak=False)}
    sets = {}
    for group, (name, kind) in kinds.items():
        if group in groups:
            packages, roots = groups[group]
            sets[name] = sorted(p.name for p in packages)
            why[name] = _why(candidates, packages, [(kind, "", roots)], weak=False)
    return sets, why


def _side_images(candidates: Candidates, pinning: Pinning, image: list[Package], data: dict) -> dict:
    """Return the upstream packages of the side images of the `data`, installed on the `image`, but the image's, with
    why they cannot be.
    """
    result = {}
    for kind in ("sign", "lint"):
        if data.get(kind):
            result[kind], result[f"{kind}_error"] = _tools(candidates, pinning, image, data, kind)
    return result


def _tools(
    candidates: Candidates, pinning: Pinning, image: list[Package], data: dict, kind: str
) -> tuple[list[str], str]:
    """Return the upstream packages installed with the tools `kind` of the `data` on the `image`, or why they cannot be,
    or are not those to lock.
    """
    needed = set(pinning.needed)
    wanted = data["runtime"]["tools"] if kind == "tools" else data[kind]
    names, error = _installed_with(candidates, pinning, image, wanted)
    if changed := pinning.changed(names, data["recorded"][kind], image):
        pinning.needed = needed
        return names, changed
    return names, error


def _base(candidates: Candidates, pinning: Pinning, data: dict, kind: str, result: dict) -> list[Package]:
    """Return the packages of the image, or of its root, as `kind` tells, and put them in the `result`, with why they
    cannot be resolved, or are not those to lock.
    """
    needed = set(pinning.needed)
    packages = (_image if kind == "image" else _root)(candidates, pinning, data, result["errors"])
    result[kind] = sorted(p.name for p in packages)
    if error := pinning.changed(result[kind], data["recorded"][kind]):
        result["errors"][kind], pinning.needed = error, needed
    return packages


def _build_roots(
    candidates: Candidates, pinning: Pinning, data: dict, root: list[Package], result: dict
) -> dict[str, list[Package]]:
    """Return the packages of the build roots, on the `root` of the image, installed, see transactions.load_root():
    those resolved after see it too. Put them in the `result`, with why they cannot be resolved, or are not those to
    lock.
    """
    if "root" in result["errors"] or not data.get("rpmdb"):
        result["errors"] |= dict.fromkeys(data["builds"], "the root of the image cannot be resolved")
        return {}
    transactions.load_root(candidates, root)
    owners = {b["name"]: b["package"] for b in data["ours"]}
    # the packages of ours each build may get: those of its dependencies, built before it
    needed = {name: {owners[b] for b in build["allowed"] if b in owners} for name, build in data["builds"].items()}
    roots = {}  # the packages of the build roots, for why
    for name, build in data["builds"].items():
        # ours of other packages than those needing it
        swappable = {b for b, owner in owners.items() if owner != name and name not in needed.get(owner, set())}
        before = set(pinning.needed)
        try:
            installed, swapped = _buildroot(candidates, pinning, root, build, swappable)
        except dnf.exceptions.Error as e:
            result["errors"][name] = str(e)
            continue
        upstream = {*(p.name for p in installed if p.reponame not in OURS), *swapped}
        names = sorted(upstream - {*result["root"]})  # but the root's, as the lock has them
        if error := pinning.changed(names, data["recorded"]["buildroots"].get(name, []), root):
            result["errors"][name], pinning.needed = error, before
            continue
        final = {p.name for p in installed}
        if removed := [p for p in root if p.name not in final]:
            query = candidates.base.sack.query().filterm(pkg=installed)
            by = {str(p): sorted(q.name for q in query.filter(obsoletes=[p])) for p in removed}
            result["errors"][name] = "dnf removes packages of the root, which the lock cannot record: " + ", ".join(
                f"{p} obsoleted by {', '.join(o)}" if o else p for p, o in sorted(by.items())
            )
            pinning.needed = before
            continue
        roots[name] = installed
        pinning.choose(installed)
        # with the upstream packages ours replace, like the root has those ours replace in the builds
        result["buildroots"][name] = sorted(upstream)
        result["ours"][name] = sorted(p.name for p in installed if p.reponame in OURS)
    return roots


def main() -> None:
    """Resolve the input of the command line into its output."""
    timings, last = {}, time.monotonic()
    data = json.loads(Path(sys.argv[1]).read_text())

    def lap(phase: str) -> None:
        nonlocal last
        timings[phase], last = round(time.monotonic() - last, 3), time.monotonic()

    lap("reading its input")
    candidates = Candidates(data)
    pinning = Pinning(candidates, data["sources"])
    lap("loading the repositories")
    result: dict = {"buildroots": {}, "ours": {}, "errors": {}, "requires": {}, "provides": {}, "runtime_errors": {}}
    image = _base(candidates, pinning, data, "image", result)
    if "image" not in result["errors"]:
        result |= _side_images(candidates, pinning, image, data)
    lap("the image and its side images")
    root = _base(candidates, pinning, data, "root", result)
    lap("the root")
    for name, declared in data["record"].items():
        try:
            result["requires"][name], result["provides"][name] = _generated(
                candidates, pinning, root, name, declared, data["wanted"]
            )
        except dnf.exceptions.Error as e:
            result["errors"][name] = str(e)
    lap("what rpm generated")
    result["why"] = {}
    if runtime := data.get("runtime"):
        needed = set(pinning.needed)
        result["runtime"], groups = _runtime(
            candidates, pinning, runtime["extra"], runtime["installer"], runtime["iso"], result["runtime_errors"]
        )
        if error := pinning.changed(result["runtime"], data["recorded"]["runtime"]):
            result["runtime_errors"]["the published packages"], pinning.needed = error, needed
        result["sets"], result["why"] = _published_sets(candidates, groups, runtime["extra"])
        if runtime["tools"]:
            result["tools"], result["tools_error"] = _tools(candidates, pinning, image, data, "tools")
    lap("what is published")
    roots = (
        _build_roots(candidates, pinning, data, root, result) if data["builds"] else {}
    )  # last: on the root installed
    lap("the build roots")
    if roots:
        result["why"] |= _why_build(candidates, data, root, roots)
    lap("why the builds need their packages")
    result |= pinning.output(data)
    lap("the packages and their versions")
    result["timings"] = timings
    Path(sys.argv[2]).write_text(json.dumps(result))


if __name__ == "__main__":
    main()
