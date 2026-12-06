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

import buildroots  # next to it, in /xcraft, like those below
import dnf
import hawkey
import images
import transactions
from candidates import Candidates
from metadata import OURS
from pinning import Pinning

if TYPE_CHECKING:
    from dnf.package import Package
    from dnf.query import Query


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
    image = images.resolved(candidates, pinning, data, "image", result)
    if "image" not in result["errors"]:
        result |= images.side_images(candidates, pinning, image, data)
    lap("the image and its side images")
    root = images.resolved(candidates, pinning, data, "root", result)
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
            result["tools"], result["tools_error"] = images.tools(candidates, pinning, image, data, "tools")
    lap("what is published")
    roots = (
        buildroots.resolved(candidates, pinning, data, root, result) if data["builds"] else {}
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
