"""The build roots of our packages: on the root of the image, installed, like build.sh installs them, with ours
rather than the upstream packages of their names, or those they obsolete, but those of ours needing the package built.
"""

from __future__ import annotations

from functools import cache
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


@cache  # for each package of each build root
def replacing(candidates: Candidates, package: Package) -> set[str]:
    """Return the packages of ours replacing the upstream `package`: of its name, or obsoleting it, like xcp-ng-release
    almalinux-release, as dnf decides, with the versions.
    """
    ours = candidates.base.sack.query().available().filter(reponame=OURS[0], obsoletes=[package])
    return {p.name for p in ours} | ({package.name} & candidates.ours.keys())


def buildroot(
    candidates: Candidates, pinning: Pinning, root: list[Package], build: Build, swappable: set[str]
) -> tuple[list[Package], set[str], set[str]]:
    """Return the build root of the `build` of a package of ours, on the `root` of the image, installed, see
    transactions.load_root(), like build.sh, with ours rather than the upstream packages of their names, or those they
    obsolete, of the root or of the build root, but those of ours not `swappable`, which need the package; the
    upstream packages of the build root ours replaced, and those of the root or of the build root ours obsoleted.
    """

    def installed(packages: list[Package], deps: list[str], allowed: set[str]) -> list[Package]:
        pinning.need(installed := transactions.installed_on_root(candidates, packages, deps, allowed))
        return installed

    def upstream(packages: list[Package], ours: set[str]) -> list[Package]:
        return [p for p in packages if p.reponame not in OURS and replacing(candidates, p) & ours]

    allowed = set(build["allowed"])
    # those of ours replacing the root's, like kernel-headers, or xcp-ng-release almalinux-release, in the builds of
    # the packages needing them
    names = {n for p in root for n in replacing(candidates, p)} & allowed
    obsoleted = {p.name for p in upstream(root, names) if p.name not in names}
    packages = [candidates.ours[n] for n in sorted(names)]
    deps, swapped, kept, alone = list(build["buildrequires"]), set[str](), set[str](), False
    root = installed(packages, deps, allowed)
    while True:
        # like build.sh, ccache with the compilers it wraps
        if {p.name for p in root} & set(CCACHE_COMPILERS) and "ccache" not in deps:
            deps.append("ccache")
            root = installed(packages, deps, allowed)
            continue
        # those of ours replacing the upstream ones the build root comes with, like kernel-headers with gcc: all at
        # once, or else one at a time, as one ours cannot replace would keep the others
        new = {n for p in root if p.reponame not in OURS for n in replacing(candidates, p) & swappable}
        if not (new := new - allowed - kept):
            return root, swapped, obsoleted
        tried = {min(new)} if alone else new
        more, replaced = [*packages, *(candidates.ours[n] for n in sorted(tried))], upstream(root, tried)
        try:
            root = installed(more, deps, allowed | tried)
        except dnf.exceptions.Error:
            if len(tried) > 1:
                alone = True
            else:
                # ours cannot replace them yet, like for a file it is not known to have: see checks.resolved_root()
                kept |= tried
            continue
        pinning.choose(replaced)  # pinned too
        allowed, packages = allowed | tried, more
        swapped |= {p.name for p in replaced}
        obsoleted |= {p.name for p in replaced if p.name not in tried}


def _shadows(candidates: Candidates, installed: list[Package]) -> dict[str, list[str]]:
    """Return the upstream packages of the build root `installed` of the names of ours, with the requirements of the
    build root they meet and ours do not, by package, like ``device-mapper-multipath requires
    libdevmapper.so.1.02()(64bit)``: why ours cannot replace them.
    """
    query = candidates.base.sack.query().filterm(pkg=installed)
    shadows = {}
    for upstream in installed:
        if upstream.reponame in OURS or not (ours := candidates.ours.get(upstream.name)):
            continue
        theirs, mine = (candidates.base.sack.query().filterm(pkg=[p]) for p in (upstream, ours))
        unmet = {
            p.name: sorted({str(r) for r in p.requires if theirs.filter(provides=r) and not mine.filter(provides=r)})
            for p in query.filter(requires=upstream.provides, name__neq=upstream.name)
        }
        shadows[upstream.name] = [f"{p} requires {', '.join(rs)}" for p, rs in sorted(unmet.items()) if rs]
    return shadows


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
            installed, swapped, obsoleted = buildroot(candidates, pinning, root, build, swappable)
        except dnf.exceptions.Error as e:
            result["errors"][name] = str(e)
            continue
        upstream = {*(p.name for p in installed if p.reponame not in OURS), *swapped}
        names = sorted(upstream - {*result["root"]})  # but the root's, as the lock has them
        if error := pinning.changed(names, data["recorded"]["buildroots"].get(name, []), root):
            result["errors"][name], pinning.needed = error, before
            continue
        final = {p.name for p in installed}
        if removed := [p for p in root if p.name not in final | obsoleted]:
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
        if obsoleted:
            result["obsoleted"][name] = sorted(obsoleted)
        if shadows := _shadows(candidates, installed):
            result["shadows"][name] = shadows
    return roots
