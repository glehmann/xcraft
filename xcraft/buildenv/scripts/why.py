"""Why each package of the sets resolved is there: by which root, of which kind, or which requirement of which
package, see reasons().
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import hawkey

if TYPE_CHECKING:
    from candidates import Candidates
    from dnf.package import Package
    from dnf.query import Query
    from request import Request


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


def reasons(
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


def of_build_roots(
    candidates: Candidates, data: Request, root: list[Package], roots: dict[str, list[Package]]
) -> dict[str, dict[str, list[str]]]:
    """Return why each package of the `root` of the image and of the build `roots`, by package of ours, is there, as
    the set build.
    """
    packages = {p.name: p for p in [*root, *(p for build in roots.values() for p in build)]}
    starts = [("root", "", [p.name for p in root])]
    starts += [("buildrequires", name, data["builds"][name]["buildrequires"]) for name in sorted(roots)]
    return {"build": reasons(candidates, list(packages.values()), starts, weak=True)}
