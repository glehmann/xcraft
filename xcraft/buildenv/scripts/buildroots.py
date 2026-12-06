"""The build roots of our packages: on the root of the image, installed, like build.sh installs them, with ours
rather than the upstream packages of their names, but those of ours needing the package built.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import dnf
import transactions  # next to it, in /xcraft, like those below
from metadata import OURS

if TYPE_CHECKING:
    from candidates import Candidates
    from dnf.package import Package
    from pinning import Pinning
    from request import Answer, Build, Request

CCACHE_COMPILERS = ["gcc", "clang"]
"""The compilers ccache wraps, which the build roots having them get ccache with, see build.sh: g++ needs gcc, and
clang++ is clang's."""


def buildroot(
    candidates: Candidates, pinning: Pinning, root: list[Package], build: Build, swappable: set[str]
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
    deps, swapped, kept = list(build["buildrequires"]), set[str](), set[str]()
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


def resolved(
    candidates: Candidates, pinning: Pinning, data: Request, root: list[Package], result: Answer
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
    roots: dict[str, list[Package]] = {}  # the packages of the build roots, for why
    for name, build in data["builds"].items():
        # ours of other packages than those needing it
        swappable = {b for b, owner in owners.items() if owner != name and name not in needed.get(owner, set())}
        before = set(pinning.needed)
        try:
            installed, swapped = buildroot(candidates, pinning, root, build, swappable)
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
