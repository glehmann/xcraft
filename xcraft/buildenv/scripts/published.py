"""What the published repositories and the ISO need: the upstream packages of our binary packages, of the extra
upstream ones, of install.img and of the repository of the ISO, and the packages of the sets of the ISO.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import dnf
import transactions  # next to it, in /xcraft, like those below
import why
from metadata import OURS

if TYPE_CHECKING:
    from candidates import Candidates
    from dnf.package import Package
    from pinning import Pinning
    from request import Request, Runtime


def generated(
    candidates: Candidates, pinning: Pinning, root: list[Package], name: str, data: Request
) -> tuple[list[str], list[str]]:
    """Return the packages the generated requirements of the built package `name` resolve to, on the `root`, with its
    packages too, which the published repositories need, and its generated capabilities and files the specs require,
    the `wanted` ones of `data`, but those it declares. It also returns the generated capabilities that upstream
    packages require, like the sonames of a library of ours of an upstream name: without them, the build roots would
    take the upstream library, for the upstream packages that require it by its sonames. Not those the upstream packages
    `replacing` names in `data` require, which ours replace: like iptables-legacy of EPEL, which requires the sonames of
    iptables-legacy-libs, they would record capabilities on the architectures whose repositories have them only.
    """
    built, declared, wanted = candidates.built[name], data["record"][name], data["wanted"]
    installed = transactions.installed(candidates, [built], [], weak=False, on=root)
    pinning.need(installed)
    others = candidates.base.sack.query().filter(pkg=installed).filter(name__neq=name)
    requires = [r for r in built.requires if str(r) not in declared["requires"]]
    upstream = (
        candidates.base.sack.query().available().filter(reponame__neq=OURS, pkg__neq=list(candidates.built.values()))
    )
    if replacing := data.get("replacing"):
        upstream = upstream.filter(name__neq=replacing)
    return (
        sorted({p.name for r in requires for p in others.filter(provides=r) or others.filter(file=str(r))}),
        # and the files, which the metadata of ours, from the specs, does not have
        sorted(
            {str(p) for p in built.provides if str(p).split(" ", 1)[0] in wanted or upstream.filter(requires=p)}
            - set(declared["provides"])
            | set(wanted) & set(built.files)
        ),
    )


def runtime(
    candidates: Candidates, pinning: Pinning, needs: Runtime, errors: dict[str, str]
) -> tuple[list[str], dict[str, tuple[list[Package], list[str]]]]:
    """Return the upstream packages our binary packages, the extra upstream RPMs, and the `extra` upstream packages of
    `needs` need, each resolved alone, on an empty system, without weak dependencies, as some of ours conflict with
    others, and the packages of the `installer`, and those of the `iso` repository, each together: some only need
    others along with another, like (libsss_sudo if sudo); and the packages of each group resolved, with its packages,
    by its name: the package, install.img or ISO.
    """
    # like dnf install, ours rather than upstream ones
    packages = {**candidates.binaries, **candidates.ours, **candidates.built}
    roots = [n for n in {*candidates.ours, *candidates.built} if not n.endswith(("-debuginfo", "-debugsource"))]
    groups = [
        *((n, [n]) for n in sorted({*roots, *needs["extra"]})),
        *((name, group) for name, group in (("install.img", needs["installer"]), ("ISO", needs["iso"])) if group),
    ]
    needed: set[str] = set()
    resolved: dict[str, tuple[list[Package], list[str]]] = {}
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


def sets(
    candidates: Candidates, groups: dict[str, tuple[list[Package], list[str]]], extra: list[str]
) -> tuple[dict[str, list[str]], dict[str, dict[str, list[str]]]]:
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
    reasons = {"base": why.reasons(candidates, list(published.values()), starts, weak=False)}
    found = {}
    for group, (name, kind) in kinds.items():
        if group in groups:
            packages, roots = groups[group]
            found[name] = sorted(p.name for p in packages)
            reasons[name] = why.reasons(candidates, packages, [(kind, "", roots)], weak=False)
    return found, reasons
