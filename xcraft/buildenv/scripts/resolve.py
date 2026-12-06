"""Write as JSON the build environment image and the build roots of an architecture, resolved from the lock.

Run as root, natively, with the dnf python API, for any architecture: ``resolve.py <input> <output>``, with the
repositories of the architecture in /etc/yum.repos.d/. Nothing is installed: dnf only resolves, against the metadata of
the repositories, with the upstream packages of the locked versions of their sources only, and a repository of our
binary packages, written from their specs.

The input has:
- ``arch``, ``suffixes``, the release suffixes of the rebuilds for an architecture, ``sources``, the locked version of
  each upstream source package, ``pins``, the version, architecture and SHA-256 of the pinned binary packages, the only
  ones of their names, versions and architectures resolved when a repository has them, ``unchecked``, the repositories
  whose packages are not signed, ``base``, the packages of the base image, ``image``, the packages installed over them,
  ``root``, those of the build root of the image, its chroot, and ``rpms``, the paths of binary packages of ours, built,
  and of extra upstream ones;
- ``ours``, our binary packages, and ``builds``, for each package of ours, its ``buildrequires`` and the ``allowed``
  binary packages of ours, of its dependencies, to resolve its build root;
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
set, see Resolver.why(), and the seconds of its phases, its ``timings``, for xcraft.timings.
"""

from __future__ import annotations

import functools
import gzip
import hashlib
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING
from xml.sax.saxutils import quoteattr

# pyright: reportPossiblyUnboundVariable=false
try:
    import dnf
    import hawkey
except ImportError:  # out of the build environment, for the tests of the helpers
    pass
if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from dnf.package import Package
    from dnf.query import Query

OPS = {"<": "LT", "<=": "LE", "=": "EQ", ">=": "GE", ">": "GT"}
OURS = ["xcraft-ours", "@commandline"]
"""The repositories of our packages: written from the specs, and built."""
CCACHE_COMPILERS = ["gcc", "clang"]
"""The compilers ccache wraps, which the build roots having them get ccache with, see build.sh: g++ needs gcc, and
clang++ is clang's."""


def canonical(sourcerpm: str, suffixes: list[str]) -> tuple[str, str]:
    """Return the name and the version-release of a source package, without the release `suffixes` of an
    architecture.
    """
    name, version, release = sourcerpm.removesuffix(".src.rpm").rsplit("-", 2)
    vr = f"{version}-{release}"
    for suffix in suffixes:
        vr = vr.replace(suffix, "")
    return name, vr


def entry(dep: str) -> str:
    """Return the repodata entry of a dependency, like ``foo >= 1:2-3``, or a rich one, like ``(a if b)``."""
    name, op, evr = (dep, "", "") if dep.startswith("(") else (*dep.split(" ", 2), "", "")[:3]
    if not op:
        return f"<rpm:entry name={quoteattr(name)}/>"
    epoch, _, vr = evr.rpartition(":")
    version, _, release = vr.partition("-")
    attrs = f' flags="{OPS[op]}" epoch="{epoch or 0}" ver={quoteattr(version)}' + (
        f" rel={quoteattr(release)}" if release else ""
    )
    return f"<rpm:entry name={quoteattr(name)}{attrs}/>"


def primary(ours: list[dict]) -> bytes:
    """Return the primary metadata of a repository of our binary packages `ours`, without the packages."""
    packages = []
    for b in ours:
        epoch, _, vr = b["evr"].rpartition(":")
        version, release = vr.rsplit("-", 1)
        deps = "".join(
            f"<rpm:{kind}>{''.join(entry(d) for d in b[kind])}</rpm:{kind}>"
            for kind in ("provides", "requires", "recommends")
            if b[kind]
        )
        nevra = f"{b['name']}-{b['evr']}.{b['arch']}"
        packages.append(
            f'<package type="rpm"><name>{b["name"]}</name><arch>{b["arch"]}</arch>'
            f'<version epoch="{epoch or 0}" ver={quoteattr(version)} rel={quoteattr(release)}/>'
            f'<checksum type="sha256" pkgid="YES">{hashlib.sha256(nevra.encode()).hexdigest()}</checksum>'
            f'<location href="{nevra}.rpm"/><format><rpm:sourcerpm>{b["package"]}.src.rpm</rpm:sourcerpm>'
            f"{deps}</format></package>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<metadata xmlns="http://linux.duke.edu/metadata/common"'
        f' xmlns:rpm="http://linux.duke.edu/metadata/rpm" packages="{len(packages)}">{"".join(packages)}</metadata>\n'
    ).encode()


def write_repo(path: Path, ours: list[dict]) -> None:
    """Write in `path` the metadata of a repository of our binary packages `ours`, without the packages."""
    metadata = primary(ours)
    compressed = gzip.compress(metadata, mtime=0)
    (path / "repodata").mkdir(parents=True)
    (path / "repodata/primary.xml.gz").write_bytes(compressed)
    (path / "repodata/repomd.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<repomd xmlns="http://linux.duke.edu/metadata/repo">'
        '<data type="primary">'
        f'<checksum type="sha256">{hashlib.sha256(compressed).hexdigest()}</checksum>'
        f'<open-checksum type="sha256">{hashlib.sha256(metadata).hexdigest()}</open-checksum>'
        f'<location href="repodata/primary.xml.gz"/><size>{len(compressed)}</size>'
        f"<open-size>{len(metadata)}</open-size>"
        "</data></repomd>\n"
    )


def versioned_names(dep: str) -> list[str]:
    """Return the names a dependency `dep` refers to with a version, like ``foo >= 1.0``, or in a rich dependency, like
    ``(pkgconfig(foo) >= 1.0 or bar)``: all its words then, with the parentheses of its syntax stripped, not those of
    the names, which the keywords and the versions do not match.
    """
    if not dep.startswith("("):
        return [words[0]] if len(words := dep.split()) == 3 else []  # noqa: PLR2004, name, operator, version
    names = []
    for word in dep.split():
        name = word
        while name.startswith("(") and name.count("(") > name.count(")"):
            name = name[1:]
        while name.endswith(")") and name.count(")") > name.count("("):
            name = name[:-1]
        names.append(name)
    return names


def evrs_of(ours: list[dict]) -> dict[str, str]:
    """Return the epoch-version-releases of the binary packages of ours `ours`, by their names and capabilities."""
    return {c.split(" ", 1)[0]: b["evr"] for b in ours for c in [b["name"], *b["provides"]]}


def follows(dep: str, evrs: dict[str, str]) -> bool:
    """Return whether the dependency `dep` refers to a capability of ours with the epoch-version-release `evrs` gives
    it, like ``foo = %{version}-%{release}``: xcraft.buildenv.resolution._unversioned() keys its version as a
    placeholder, so another release either changes both alike, which resolves the same, or leaves `dep` in the key as
    is.
    """
    return len(words := dep.split()) == 3 and evrs.get(words[0]) == words[2]  # noqa: PLR2004, name, operator, version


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


def _named(package: Package) -> set[str]:
    """Return the names the dependencies of `package` refer to, those of rich ones too."""
    deps = [str(d) for d in [*package.requires, *package.recommends]]
    return {n for d in deps for n in (versioned_names(d) if d.startswith("(") else [d.split(" ", 1)[0]])}


class Resolver:
    """dnf, on the repositories of the architecture of `data`, with the upstream packages of the locked versions only,
    and ours.
    """

    def __init__(self, data: dict) -> None:
        """Load the repositories, with the upstream packages of the other versions excluded."""
        self.data = data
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
        self.needed: set[str] = set()
        """The upstream source packages of what was resolved."""
        self.chosen: dict[str, Package] = {}
        """The upstream packages to pin of those resolved, by name: see choose()."""
        self.conflicts: set[str] = set()
        """The upstream packages resolved in several versions, which the lock cannot pin, with them."""
        self.excluded_from_weak = base.sack.query().filter(empty=True)
        base._set_excludes_from_weak_to_goal = self._set_excludes_from_weak  # noqa: SLF001, see _set_excludes_from_weak()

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

    def changed(self, names: list[str], recorded: list[str], base: Sequence[Package] = ()) -> str:
        """Return why the packages `names`, resolved on the `base`, are not those to lock rather than the `recorded`
        ones, if so: some were published again, with other contents than pinned, whose dependencies may be others, or
        some of the base were, whose dependencies, like ``(foo if bar)``, name packages not recorded.
        """
        if set(names) == set(recorded):
            return ""
        added = [p for n in {*names} - {*recorded} if (p := self.chosen.get(n) or self.binaries.get(n))]
        new = {c for p in added for c in [p.name, *(str(d).split(" ", 1)[0] for d in p.provides), *p.files]}
        again = [p.name for p in base if p.name in self.republished and _named(p) & new]
        sources = sorted({self.republished[n] for n in [*names, *again] if n in self.republished})
        if not sources:
            return ""
        return (
            f"the repositories have other contents of the pinned {', '.join(sources)}: xcraft lock --update "
            f"{' '.join(sources)} pins them again"
        )

    def canonical(self, sourcerpm: str) -> tuple[str, str]:
        """Return the name and the version-release of a source package, as locked."""
        return canonical(sourcerpm, self.data["suffixes"])

    def choose(self, packages: Iterable[Package]) -> None:
        """Pin the upstream ones of `packages`, resolved: not the latest of their names, when they are others."""
        for p in packages:
            if p.reponame in OURS:
                continue
            # any of the repositories having the same one, the same each time, whatever the one dnf gets it from
            latest = self.binaries.get(p.name)
            chosen = self.chosen.setdefault(p.name, latest if latest is not None and str(latest) == str(p) else p)
            if str(chosen) != str(p) and {self.canonical(c.sourcerpm)[0] for c in (chosen, p)} <= {
                *self.data["sources"]
            }:
                self.conflicts.add(f"{p.name} {' and '.join(sorted(f'{c.evr}.{c.arch}' for c in (chosen, p)))}")

    def add(self, dep: str) -> None:
        """Add a requirement to the goal, like dnf builddep: by provides, or else by file."""
        selector = dnf.selector.Selector(self.base.sack)
        selector.set(provides=dep)
        if not selector.matches() and dep.startswith("/"):
            selector = dnf.selector.Selector(self.base.sack)
            selector.set(file=dep)
        if not selector.matches() and not dep.startswith("("):
            msg = f"nothing provides {dep}: when a package of ours does, build it first"
            raise dnf.exceptions.Error(msg)
        self.base._goal.install(select=selector)  # noqa: SLF001, like dnf builddep

    def unmet_weak(self, packages: list[Package]) -> list[Package]:
        """Return the providers of the weak dependencies of `packages` they do not have, like
        exclude_from_weak_autodetect of dnf: they are not installed as weak dependencies after them.
        """
        names = {p.name for p in packages}
        available = self.base.sack.query().available()
        providers = [p for p in available.filter(supplements=packages) if p.name not in names]
        for r in {r for p in packages for r in p.recommends}:
            found = available.filter(provides=r)
            if not any(p.name in names for p in found):
                providers.extend(found)
        return providers

    def _set_excludes_from_weak(self) -> None:
        """Exclude `excluded_from_weak` from the weak dependencies, as dnf excludes those of exclude_from_weak, but
        without parsing their names again, by package, which took most of the time of resolving the build roots.
        """
        goal = self.base._goal  # noqa: SLF001, as dnf does
        goal.reset_exclude_from_weak()
        if self.base.conf.exclude_from_weak_autodetect:
            goal.exclude_from_weak_autodetect()
        goal.add_exclude_from_weak(self.excluded_from_weak)

    def resolve(
        self,
        packages: list[Package],
        deps: list[str],
        *,
        weak: bool,
        installed: Sequence[Package] = (),
        exclude_from_weak: Sequence[Package] = (),
    ) -> list[Package]:
        """Return the packages to install for `packages`, and the requirements `deps`, on the `installed` ones, which
        those replacing them, by obsoleting them, can leave out, like xcp-ng-release almalinux-release.
        """
        base = self.base
        base.reset(goal=True)
        base.conf.install_weak_deps = weak
        # those of the same NEVRAs, of any repository, like dnf's exclude_from_weak, see _set_excludes_from_weak()
        nevras = {str(p) for p in exclude_from_weak}
        same_names = base.sack.query().available().filter(name=sorted({p.name for p in exclude_from_weak}))
        self.excluded_from_weak = same_names.filter(pkg=[p for p in same_names if str(p) in nevras])
        # There is no system repository: these packages are available, never already installed.
        for items, optional in ((installed, True), (packages, False)):
            for p in items:
                selector = dnf.selector.Selector(base.sack)
                selector.set(pkg=[p])
                base._goal.install(select=selector, optional=optional)  # noqa: SLF001, like dnf package_install
        for dep in deps:
            self.add(dep)
        base.resolve()
        result = list(base.transaction.install_set)
        self.needed.update(self.canonical(p.sourcerpm)[0] for p in result if p.reponame not in OURS)
        return result

    def image(self, errors: dict[str, str]) -> list[Package]:
        """Return the packages of the image, like the Containerfile installs them: without weak dependencies, and
        without ours, with those of the base image, as the check of the image allows pinned packages only.
        """
        return self._installed([*self.data["image"], *self.data["base"]], "image", errors)

    def root(self, errors: dict[str, str]) -> list[Package]:
        """Return the packages of the build root of the image, like the Containerfile installs them in /buildroot:
        alone, without those of the base image, without weak dependencies, and without ours.
        """
        return self._installed(self.data["root"], "root", errors)

    def _installed(self, wanted: list[str], what: str, errors: dict[str, str]) -> list[Package]:
        """Return the packages installing the `wanted` ones on an empty system, without weak dependencies and without
        ours, with why they cannot be in `errors`, under `what`.
        """
        ours = self.base.sack.query().filter(reponame=OURS)
        self.base.sack.add_excludes(ours)
        try:
            if missing := sorted({n for n in wanted if n not in self.binaries}):
                errors[what] = f"not in the repositories, in the locked version: {', '.join(missing)}"
                return []
            installed = self.resolve([self.binaries[n] for n in wanted], [], weak=False)
        except dnf.exceptions.Error as e:
            errors[what] = str(e)
            return []
        finally:
            self.base.sack.remove_excludes(ours)
        self.choose(installed)
        return installed

    def buildroot(
        self, root: list[Package], build: dict, unmet_weak: list[Package], swappable: set[str]
    ) -> tuple[list[Package], set[str]]:
        """Return the build root of the `build` of a package of ours, on the `root` of the image, like dnf builddep,
        with the weak dependencies, but the `unmet_weak` ones of the root, and with ours rather than the upstream
        packages of their names, of the root or of the build root, but those of ours not `swappable`, which need the
        package; and the upstream packages of the build root ours replaced.
        """
        allowed = set(build["allowed"])
        # those of ours replacing the root's, like kernel-headers, in the builds of the packages needing them
        packages = [self.ours[p.name] for p in root if p.name in allowed]
        installed = [p for p in root if p.name not in allowed]
        deps, swapped, kept = list(build["buildrequires"]), set(), set()
        root = self._buildroot(packages, deps, installed, allowed, unmet_weak)
        while True:
            # like build.sh, ccache with the compilers it wraps
            if {p.name for p in root} & set(CCACHE_COMPILERS) and "ccache" not in deps:
                deps.append("ccache")
                root = self._buildroot(packages, deps, installed, allowed, unmet_weak)
                continue
            # those of ours replacing the upstream ones the build root comes with, like kernel-headers with gcc
            if not (new := {p.name for p in root if p.reponame not in OURS and p.name in swappable} - allowed - kept):
                return root, swapped
            more = [*packages, *(self.ours[n] for n in sorted(new))]
            replaced = [p for p in root if p.name in new]
            try:
                root = self._buildroot(more, deps, installed, allowed | new, unmet_weak)
            except dnf.exceptions.Error:
                # those ours cannot replace yet, like for a file they are not known to have: see checks.resolved_root()
                kept |= new
                continue
            self.choose(replaced)  # pinned too
            allowed, swapped, packages = allowed | new, swapped | new, more

    def _buildroot(
        self,
        packages: list[Package],
        deps: list[str],
        installed: list[Package],
        allowed: set[str],
        unmet_weak: list[Package],
    ) -> list[Package]:
        """Return the packages to install for `packages` and `deps` on the `installed` ones, with only the `allowed`
        packages of ours.
        """
        others = self.base.sack.query().filter(reponame="xcraft-ours").filter(name__neq=list(allowed))
        self.base.sack.add_excludes(others)
        try:
            return self.resolve(packages, deps, weak=True, installed=installed, exclude_from_weak=unmet_weak)
        finally:
            self.base.sack.remove_excludes(others)

    def runtime(
        self, extra: list[str], installer: list[str], iso: list[str], errors: dict[str, str]
    ) -> tuple[list[str], dict[str, tuple[list[Package], list[str]]]]:
        """Return the upstream packages our binary packages, the extra upstream RPMs, and the `extra` upstream packages
        need, each resolved alone, on an empty system, without weak dependencies, as some of ours conflict with others,
        and the packages of the `installer`, and those of the `iso` repository, each together: some only need others
        along with another, like (libsss_sudo if sudo); and the packages of each group resolved, with its packages, by
        its name: the package, install.img or ISO.
        """
        packages = {**self.binaries, **self.ours, **self.built}  # like dnf install, ours rather than upstream ones
        roots = [n for n in {*self.ours, *self.built} if not n.endswith(("-debuginfo", "-debugsource"))]
        groups = [
            *((n, [n]) for n in sorted({*roots, *extra})),
            *((name, group) for name, group in (("install.img", installer), ("ISO", iso)) if group),
        ]
        needed, resolved = set(), {}
        for name, group in groups:
            try:
                installed = self.resolve(
                    [packages[n] for n in group if n in packages], [n for n in group if n not in packages], weak=False
                )
                needed |= {p.name for p in installed if p.reponame not in OURS}
                self.choose(installed)
                resolved[name] = (installed, group)
            except dnf.exceptions.Error as e:
                errors[name] = str(e)
        return sorted(needed), resolved

    def why(
        self, packages: list[Package], roots: list[tuple[str, str, list[str]]], *, weak: bool
    ) -> dict[str, list[str]]:
        """Return why each of the `packages` is there, by name, as [kind, by, requirement]: by a breadth-first walk
        from the `roots`, of their kind, like ours, extra or image, or buildrequires by a package of ours, and of their
        requirements, then of the requirements of the packages reached, kind requires, by their names, and with
        `weak`, of their recommendations, kind recommends, to their providers among the `packages`. The first way found
        only: those required by several get one.
        """
        query = self.base.sack.query().filterm(pkg=packages)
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

    def tools(self, image: list[Package], tools: list[str]) -> tuple[list[str], str]:
        """Return the upstream packages installed with the `tools` on the `image`, without weak dependencies, but the
        image's, or why they cannot be.
        """
        ours = self.base.sack.query().filter(reponame=OURS)
        self.base.sack.add_excludes(ours)
        try:
            packages = [self.binaries[n] for n in tools if n in self.binaries]
            installed = self.resolve(
                packages, [n for n in tools if n not in self.binaries], weak=False, installed=image
            )
        except dnf.exceptions.Error as e:
            return [], str(e)
        finally:
            self.base.sack.remove_excludes(ours)
        self.choose(installed)
        return sorted({p.name for p in installed} - {p.name for p in image}), ""

    def generated(self, root: list[Package], name: str, declared: dict) -> tuple[list[str], list[str]]:
        """Return the packages the generated requirements of the built package `name` resolve to, on the `root`, with
        its packages too, which the published repositories need, and its generated capabilities and files the specs
        require, but those it `declared`.
        """
        built = self.built[name]
        installed = self.resolve([built], [], weak=False, installed=root)
        others = self.base.sack.query().filter(pkg=installed).filter(name__neq=name)
        generated = [r for r in built.requires if str(r) not in declared["requires"]]
        wanted = set(self.data["wanted"])
        return (
            sorted({p.name for r in generated for p in others.filter(provides=r) or others.filter(file=str(r))}),
            # and the files, which the metadata of ours, from the specs, does not have
            sorted(
                {str(p) for p in built.provides if str(p).split(" ", 1)[0] in wanted} - set(declared["provides"])
                | wanted & set(built.files)
            ),
        )

    def versioned(self) -> dict[str, str]:
        """Return the binary packages of ours a package of the repositories, upstream or ours, a build of ours, or what
        is published refers to with a version, or in a rich dependency, by any of their names, with their
        epoch-version-releases: their other versions may resolve otherwise, which xcraft.buildenv.resolution checks
        before using what this resolved for others.
        """
        providers: dict[str, set[str]] = {}  # the names of ours, and their capabilities, to those having them
        for p in self.ours.values():
            for name in [p.name, *(str(c).split(" ", 1)[0] for c in p.provides)]:
                providers.setdefault(name, set()).add(p.name)
        if not providers:
            return {}
        relations = ("requires", "recommends", "suggests", "supplements", "enhances", "conflicts", "obsoletes")
        query = self.base.sack.query().available().filter(reponame__neq="xcraft-ours")
        # those naming one of ours only, which most do not, the split of all took most of the time of the resolution
        naming = re.compile("|".join(map(re.escape, providers))).search
        deps = [dep for p in query for r in relations for d in getattr(p, r) if naming(dep := str(d))]
        # and those of ours, with their build requirements, from the specs, but the versions following the packages
        # referred to, and the requests of what is published, not in the metadata of packages
        ours, evrs = self.data["ours"], evrs_of(self.data["ours"])
        deps += [d for b in ours for kind in ("requires", "recommends") for d in b[kind] if not follows(d, evrs)]
        builds = self.data.get("builds", {}).values()
        deps += [r for build in builds for r in build["buildrequires"] if not follows(r, evrs)]
        runtime = self.data.get("runtime", {})
        deps += [*runtime.get("extra", []), *runtime.get("installer", []), *runtime.get("iso", [])]
        found = {b for dep in deps for name in versioned_names(dep) for b in providers.get(name, ())}
        return {name: self.ours[name].evr for name in sorted(found)}

    def by_version(self, vrs: set[str]) -> list[str]:
        """Return the versions-releases `vrs`, oldest first."""

        def compare(a: str, b: str) -> int:
            return hawkey.split_nevra(f"x-0:{a}.noarch").evr_cmp(hawkey.split_nevra(f"x-0:{b}.noarch"), self.base.sack)

        return sorted(vrs, key=functools.cmp_to_key(compare))


def _sha256(package: Package) -> str:
    """Return the SHA-256 of the RPM of `package`, which the lock pins it by: the repositories give it."""
    if not package.chksum or package.chksum[0] != hawkey.CHKSUM_SHA256:
        sys.exit(f"no SHA-256 of {package} in the metadata of its repository: the lock cannot pin it")
    return package.chksum[1].hex()


def _why_build(resolver: Resolver, data: dict, root: list[Package], roots: dict[str, list[Package]]) -> dict[str, dict]:
    """Return why each package of the `root` of the image and of the build `roots`, by package of ours, is there, as
    the set build.
    """
    packages = {p.name: p for p in [*root, *(p for build in roots.values() for p in build)]}
    starts = [("root", "", [p.name for p in root])]
    starts += [("buildrequires", name, data["builds"][name]["buildrequires"]) for name in sorted(roots)]
    return {"build": resolver.why(list(packages.values()), starts, weak=True)}


def _published_sets(
    resolver: Resolver, groups: dict[str, tuple[list[Package], list[str]]], extra: list[str]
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
    why = {"base": resolver.why(list(published.values()), starts, weak=False)}
    sets = {}
    for group, (name, kind) in kinds.items():
        if group in groups:
            packages, roots = groups[group]
            sets[name] = sorted(p.name for p in packages)
            why[name] = resolver.why(packages, [(kind, "", roots)], weak=False)
    return sets, why


def _packages(resolver: Resolver, locked: dict[str, str]) -> dict[str, dict]:
    """Return the binary packages of the `locked` source packages: those chosen, and the latest of each other name.
    Exit when the lock cannot pin them.
    """
    packages = {
        name: {"evr": p.evr, "arch": p.arch, "source": source, "repo": p.reponame, "sha256": _sha256(p)}
        for name, p in {**resolver.binaries, **resolver.chosen}.items()
        if (source := resolver.canonical(p.sourcerpm)[0]) in locked
    }
    if multiarch := sorted(resolver.multiarch & packages.keys()):
        sys.exit(f"upstream packages of several architectures, which the lock cannot pin: {', '.join(multiarch)}")
    if resolver.conflicts:
        problem = "upstream packages resolved in several versions, of which the lock can pin one only"
        sys.exit(f"{problem}: {', '.join(sorted(resolver.conflicts))}")
    return packages


def _unsigned(resolver: Resolver, unchecked: list[str], packages: dict[str, dict]) -> list[str]:
    """Return the locked binary `packages` the `unchecked` repositories have, of the same checksums."""
    if not unchecked:
        return []
    found = resolver.base.sack.query().available().filter(reponame=unchecked)
    same = {(p.name, p.evr, p.arch, p.chksum[1].hex()) for p in found if p.chksum}
    return sorted(name for name, p in packages.items() if (name, p["evr"], p["arch"], p["sha256"]) in same)


def _side_images(resolver: Resolver, image: list[Package], data: dict) -> dict:
    """Return the upstream packages of the side images of the `data`, installed on the `image`, but the image's, with
    why they cannot be.
    """
    result = {}
    for kind in ("sign", "lint"):
        if data.get(kind):
            result[kind], result[f"{kind}_error"] = _tools(resolver, image, data, kind)
    return result


def _tools(resolver: Resolver, image: list[Package], data: dict, kind: str) -> tuple[list[str], str]:
    """Return the upstream packages installed with the tools `kind` of the `data` on the `image`, or why they cannot be,
    or are not those to lock.
    """
    needed = set(resolver.needed)
    wanted = data["runtime"]["tools"] if kind == "tools" else data[kind]
    names, error = resolver.tools(image, wanted)
    if changed := resolver.changed(names, data["recorded"][kind], image):
        resolver.needed = needed
        return names, changed
    return names, error


def _base(resolver: Resolver, data: dict, kind: str, result: dict) -> list[Package]:
    """Return the packages of the image, or of its root, as `kind` tells, and put them in the `result`, with why they
    cannot be resolved, or are not those to lock.
    """
    needed = set(resolver.needed)
    packages = (resolver.image if kind == "image" else resolver.root)(result["errors"])
    result[kind] = sorted(p.name for p in packages)
    if error := resolver.changed(result[kind], data["recorded"][kind]):
        result["errors"][kind], resolver.needed = error, needed
    return packages


def _build_roots(
    resolver: Resolver, data: dict, root: list[Package], unmet_weak: list[Package], result: dict
) -> dict[str, list[Package]]:
    """Return the packages of the build roots, on the `root` of the image, and put them in the `result`, with why they
    cannot be resolved, or are not those to lock.
    """
    owners = {b["name"]: b["package"] for b in data["ours"]}
    # the packages of ours each build may get: those of its dependencies, built before it
    needed = {name: {owners[b] for b in build["allowed"] if b in owners} for name, build in data["builds"].items()}
    roots = {}  # the packages of the build roots, for why
    for name, build in data["builds"].items():
        # ours of other packages than those needing it
        swappable = {b for b, owner in owners.items() if owner != name and name not in needed.get(owner, set())}
        before = set(resolver.needed)
        try:
            installed, swapped = resolver.buildroot(root, build, unmet_weak, swappable)
        except dnf.exceptions.Error as e:
            result["errors"][name] = str(e)
            continue
        upstream = {*(p.name for p in installed if p.reponame not in OURS), *swapped}
        names = sorted(upstream - {*result["root"]})  # but the root's, as the lock has them
        if error := resolver.changed(names, data["recorded"]["buildroots"].get(name, []), root):
            result["errors"][name], resolver.needed = error, before
            continue
        roots[name] = installed
        resolver.choose(installed)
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
    resolver = Resolver(data)
    lap("loading the repositories")
    result: dict = {"buildroots": {}, "ours": {}, "errors": {}, "requires": {}, "provides": {}, "runtime_errors": {}}
    image = _base(resolver, data, "image", result)
    if "image" not in result["errors"]:
        result |= _side_images(resolver, image, data)
    lap("the image and its side images")
    root = _base(resolver, data, "root", result)
    unmet_weak = resolver.unmet_weak(root)
    lap("the root")
    roots = _build_roots(resolver, data, root, unmet_weak, result)
    lap("the build roots")
    for name, declared in data["record"].items():
        try:
            result["requires"][name], result["provides"][name] = resolver.generated(root, name, declared)
        except dnf.exceptions.Error as e:
            result["errors"][name] = str(e)
    lap("what rpm generated")
    result["why"] = _why_build(resolver, data, root, roots) if roots else {}
    lap("why the builds need their packages")
    if runtime := data.get("runtime"):
        needed = set(resolver.needed)
        result["runtime"], groups = resolver.runtime(
            runtime["extra"], runtime["installer"], runtime["iso"], result["runtime_errors"]
        )
        if error := resolver.changed(result["runtime"], data["recorded"]["runtime"]):
            result["runtime_errors"]["the published packages"], resolver.needed = error, needed
        result["sets"], why = _published_sets(resolver, groups, runtime["extra"])
        result["why"] |= why
        if runtime["tools"]:
            result["tools"], result["tools_error"] = _tools(resolver, image, data, "tools")
    lap("what is published")
    locked = data["sources"]
    result["packages"] = _packages(resolver, locked)
    result["unsigned"] = _unsigned(resolver, data.get("unchecked", []), result["packages"])
    result["republished"] = sorted(resolver.republished)
    result["unlocked"] = sorted(resolver.needed - locked.keys())
    if "builds" in data:  # see xcraft.buildenv.resolution._unversioned()
        result["versioned"] = resolver.versioned()
    result["versions"] = {
        s: resolver.by_version(resolver.versions[s])
        for s in {*result["unlocked"], *data["versions"]}
        if s in resolver.versions
    }
    result["repos"] = {s: sorted(resolver.repos[s]) for s in result["versions"]}
    lap("the packages and their versions")
    result["timings"] = timings
    Path(sys.argv[2]).write_text(json.dumps(result))


if __name__ == "__main__":
    main()
