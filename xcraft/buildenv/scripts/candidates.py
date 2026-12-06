"""What dnf may choose from, for an architecture: the upstream packages of the repositories, in the locked versions of
their source packages only, of the pinned contents, and ours, written from their specs, and built.
"""

from __future__ import annotations

import functools
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import dnf
import hawkey
from metadata import OURS, canonical, write_repo  # next to it, in /xcraft

if TYPE_CHECKING:
    from dnf.package import Package
    from request import Request


class Candidates:
    """dnf, on the repositories of the architecture of `data`, with the upstream packages of the locked versions only,
    and ours: those of the latest of each name, `binaries`, our binary packages, `ours`, written from their specs, and
    `built`, and the available `versions` of each upstream source package, with the `repos` of their binary packages.
    """

    def __init__(self, data: Request) -> None:
        """Load the repositories, with the upstream packages of the other versions excluded."""
        self.suffixes = data["suffixes"]
        base = self.base = dnf.Base()
        base.conf.read()
        base.conf.installroot = tempfile.mkdtemp()
        base.conf.substitutions["arch"] = data["arch"]
        base.conf.substitutions["basearch"] = dnf.rpm.basearch(data["arch"])
        base.read_all_repos()
        # at the same path each time, for the same directory in the dnf cache, shared by the containers
        ours = Path("/xcraft-ours")
        write_repo(ours, data["ours"])
        repo = base.repos.add_new_repo("xcraft-ours", base.conf, baseurl=[ours.as_uri()], priority=1)
        # read again, even when cached in the same second, like that of another project resolved just before: dnf
        # keeps it then, even with metadata_expire=0
        repo._repo.expire()  # noqa: SLF001, like dnf expire-cache
        base.fill_sack(load_system_repo=False)
        self.built = {p.name: p for p in base.add_remote_rpms(data["rpms"])}
        self.versions: dict[str, set[str]] = {}
        self.repos: dict[str, set[str]] = {}  # of their binary packages, by source package
        sources: dict[str, tuple[str, str]] = {}  # by source RPM, which many binaries share
        excluded = []
        for p in base.sack.query().available().filter(reponame__neq=OURS):
            if (sourcerpm := p.sourcerpm) not in sources:
                sources[sourcerpm] = self.canonical(sourcerpm)
            source, vr = sources[sourcerpm]
            self.versions.setdefault(source, set()).add(vr)
            self.repos.setdefault(source, set()).add(p.reponame)
            if source in data["sources"] and vr != data["sources"][source]:
                excluded.append(p)
        base.sack.add_excludes(excluded)
        self.republished: dict[str, str] = {}
        """The pinned packages the repositories have with other contents only, with their source packages."""
        self._exclude_other_contents(data.get("pins", {}))
        # the latest of each name, of all its architectures
        latest = base.sack.query().available().filter(reponame__neq=OURS).latest()
        self.binaries: dict[str, Package] = {}
        others = []
        # those of our copies first, for the repositories' to be taken rather than other contents of the same version
        for p in sorted(latest, key=lambda p: not p.reponame.startswith("xcraft-upstream-")):
            if (other := self.binaries.get(p.name)) is None or p.evr_cmp(other) >= 0:
                self.binaries[p.name] = p
                if other is not None and str(other) == str(p) and other.chksum != p.chksum:
                    others.append(other)
        base.sack.add_excludes(others)
        # those of several architectures in that version, like the multilib packages: the lock pins one by name
        self.multiarch = {
            p.name for p in latest if p.arch != self.binaries[p.name].arch and p.evr_cmp(self.binaries[p.name]) == 0
        }
        self.ours = {p.name: p for p in base.sack.query().available().filter(reponame="xcraft-ours")}

    def _exclude_other_contents(self, pins: dict[str, list[str]]) -> None:
        """Exclude the packages of the versions and architectures of the `pins`, but of other contents: those pinned are
        installed, which may have other dependencies. Not when no repository has the pinned one.
        """
        others: dict[str, list[Package]] = {}
        found = set()
        for p in self.base.sack.query().available().filter(reponame__neq=OURS, name=list(pins)):
            evr, arch, sha256 = pins[p.name]
            if (p.evr, p.arch) == (evr, arch):
                if p.chksum and p.chksum[1].hex() == sha256:
                    found.add(p.name)
                else:
                    others.setdefault(p.name, []).append(p)
        self.republished = {n: self.canonical(others[n][0].sourcerpm)[0] for n in sorted(others.keys() - found)}
        self.base.sack.add_excludes([p for name in found & others.keys() for p in others[name]])

    def canonical(self, sourcerpm: str) -> tuple[str, str]:
        """Return the name and the version-release of a source package, as locked."""
        return canonical(sourcerpm, self.suffixes)

    def by_version(self, vrs: set[str]) -> list[str]:
        """Return the versions-releases `vrs`, oldest first."""

        def compare(a: str, b: str) -> int:
            return hawkey.split_nevra(f"x-0:{a}.noarch").evr_cmp(hawkey.split_nevra(f"x-0:{b}.noarch"), self.base.sack)

        return sorted(vrs, key=functools.cmp_to_key(compare))
