"""What rpm generated for our binary packages, built: the packages their generated requirements resolve to, and their
generated capabilities and files our specs or the upstream packages require.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import transactions  # next to it, in /xcraft
from metadata import OURS  # next to it, in /xcraft

if TYPE_CHECKING:
    from candidates import Candidates
    from dnf.package import Package
    from pinning import Pinning
    from request import Declared


def dependencies(
    candidates: Candidates,
    pinning: Pinning,
    root: list[Package],
    name: str,
    declared: Declared,
    wanted: list[str],
    replacing: list[str],
) -> tuple[list[str], list[str]]:
    """Return the packages the generated requirements of the built package `name` resolve to, on the `root`, with its
    packages too, which the published repositories need, and its generated capabilities and files the specs require,
    the `wanted` ones, but those it `declared`. It also returns the generated capabilities that upstream packages
    require, like the sonames of a library of ours of an upstream name: without them, the build roots would take the
    upstream library, for the upstream packages that require it by its sonames. Not those the upstream packages
    `replacing` names require, which ours replace: like iptables-legacy of EPEL, which requires the sonames of
    iptables-legacy-libs, they would record capabilities on the architectures whose repositories have them only.
    """
    built = candidates.built[name]
    installed = transactions.installed(candidates, [built], [], weak=False, on=root)
    pinning.need(installed)
    others = candidates.base.sack.query().filter(pkg=installed).filter(name__neq=name)
    generated = [r for r in built.requires if str(r) not in declared["requires"]]
    upstream = (
        candidates.base.sack.query().available().filter(reponame__neq=OURS, pkg__neq=list(candidates.built.values()))
    )
    upstream = upstream.filter(name__neq=replacing) if replacing else upstream
    return (
        sorted({p.name for r in generated for p in others.filter(provides=r) or others.filter(file=str(r))}),
        # and the files, which the metadata of ours, from the specs, does not have
        sorted(
            {str(p) for p in built.provides if str(p).split(" ", 1)[0] in wanted or upstream.filter(requires=p)}
            - set(declared["provides"])
            | set(wanted) & set(built.files)
        ),
    )
