"""What the lock gets of the resolutions: the upstream source packages they need, the binary packages they chose, to
pin, and those they chose in several versions, which it cannot pin.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import hawkey
from metadata import OURS, versioned_names  # next to it, in /xcraft

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from candidates import Candidates
    from dnf.package import Package
    from request import Answer, Pinned, Request


def _named(package: Package) -> set[str]:
    """Return the names the dependencies of `package` refer to, those of rich ones too."""
    deps = [str(d) for d in [*package.requires, *package.recommends]]
    return {n for d in deps for n in (versioned_names(d) if d.startswith("(") else [d.split(" ", 1)[0]])}


def _sha256(package: Package) -> str:
    """Return the SHA-256 of the RPM of `package`, which the lock pins it by: the repositories give it."""
    if not package.chksum or package.chksum[0] != hawkey.CHKSUM_SHA256:
        sys.exit(f"no SHA-256 of {package} in the metadata of its repository: the lock cannot pin it")
    return package.chksum[1].hex()


class Pinning:
    """What the resolutions on the `candidates` give the lock, of the `locked` versions of the upstream source
    packages.
    """

    def __init__(self, candidates: Candidates, locked: dict[str, str]) -> None:
        """Start with nothing resolved."""
        self.candidates, self.locked = candidates, locked
        self.needed: set[str] = set()
        """The upstream source packages of what was resolved."""
        self.chosen: dict[str, Package] = {}
        """The upstream packages to pin of those resolved, by name: see choose()."""
        self.conflicts: set[str] = set()
        """The upstream packages resolved in several versions, which the lock cannot pin, with them."""

    def need(self, packages: Iterable[Package]) -> None:
        """Record the upstream source packages of `packages`, resolved."""
        self.needed.update(self.candidates.canonical(p.sourcerpm)[0] for p in packages if p.reponame not in OURS)

    def choose(self, packages: Iterable[Package]) -> None:
        """Pin the upstream ones of `packages`, resolved: not the latest of their names, when they are others."""
        for p in packages:
            if p.reponame in OURS:
                continue
            # any of the repositories having the same one, the same each time, whatever the one dnf gets it from
            latest = self.candidates.binaries.get(p.name)
            chosen = self.chosen.setdefault(p.name, latest if latest is not None and str(latest) == str(p) else p)
            if str(chosen) != str(p) and {self.candidates.canonical(c.sourcerpm)[0] for c in (chosen, p)} <= {
                *self.locked
            }:
                self.conflicts.add(f"{p.name} {' and '.join(sorted(f'{c.evr}.{c.arch}' for c in (chosen, p)))}")

    def changed(self, names: list[str], recorded: list[str], base: Sequence[Package] = ()) -> str:
        """Return why the packages `names`, resolved on the `base`, are not those to lock rather than the `recorded`
        ones, if so: some were published again, with other contents than pinned, whose dependencies may be others, or
        some of the base were, whose dependencies, like ``(foo if bar)``, name packages not recorded.
        """
        if set(names) == set(recorded):
            return ""
        republished = self.candidates.republished
        added = [p for n in {*names} - {*recorded} if (p := self.chosen.get(n) or self.candidates.binaries.get(n))]
        new = {c for p in added for c in [p.name, *(str(d).split(" ", 1)[0] for d in p.provides), *p.files]}
        again = [p.name for p in base if p.name in republished and _named(p) & new]
        sources = sorted({republished[n] for n in [*names, *again] if n in republished})
        if not sources:
            return ""
        return (
            f"the repositories have other contents of the pinned {', '.join(sources)}: xcraft lock --update "
            f"{' '.join(sources)} pins them again"
        )

    def _packages(self) -> dict[str, Pinned]:
        """Return the binary packages of the locked source packages: those chosen, and the latest of each other name.
        Exit when the lock cannot pin them.
        """
        packages: dict[str, Pinned] = {
            name: {"evr": p.evr, "arch": p.arch, "source": source, "repo": p.reponame, "sha256": _sha256(p)}
            for name, p in {**self.candidates.binaries, **self.chosen}.items()
            if (source := self.candidates.canonical(p.sourcerpm)[0]) in self.locked
        }
        if multiarch := sorted(self.candidates.multiarch & packages.keys()):
            sys.exit(f"upstream packages of several architectures, which the lock cannot pin: {', '.join(multiarch)}")
        if self.conflicts:
            problem = "upstream packages resolved in several versions, of which the lock can pin one only"
            sys.exit(f"{problem}: {', '.join(sorted(self.conflicts))}")
        return packages

    def _unsigned(self, unchecked: list[str], packages: dict[str, Pinned]) -> list[str]:
        """Return the locked binary `packages` the `unchecked` repositories have, of the same checksums."""
        if not unchecked:
            return []
        found = self.candidates.base.sack.query().available().filter(reponame=unchecked)
        same = {(p.name, p.evr, p.arch, p.chksum[1].hex()) for p in found if p.chksum}
        return sorted(name for name, p in packages.items() if (name, p["evr"], p["arch"], p["sha256"]) in same)

    def answer(self, data: Request, result: Answer) -> None:
        """Put in the `result` what the lock gets, for the request `data`: the binary ``packages`` of the locked source
        packages, those of them not signed, ``unsigned``, those ``republished``, the ``unlocked`` source packages
        needed, and the ``versions`` of those and of those `data` asks for, with the ``repos`` of their binary packages.
        """
        candidates = self.candidates
        packages = self._packages()
        unlocked = sorted(self.needed - self.locked.keys())
        versions = {
            s: candidates.by_version(candidates.versions[s])
            for s in {*unlocked, *data["versions"]}
            if s in candidates.versions
        }
        result["packages"], result["unsigned"] = packages, self._unsigned(data.get("unchecked", []), packages)
        result["republished"], result["unlocked"] = sorted(candidates.republished), unlocked
        result["versions"], result["repos"] = versions, {s: sorted(candidates.repos[s]) for s in versions}
