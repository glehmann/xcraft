"""Pin one upstream source version across architectures in xcraft.lock, allowing rebuild suffixes like .alma_altarch.
Changing a pin in a build root changes the package's build key. See buildlock for facts known only after building.
"""

from __future__ import annotations

import json
import tomllib
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, model_validator

from xcraft.process import changes

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project


class Locked(BaseModel):
    """An upstream binary package of a locked source package, on an architecture."""

    model_config = ConfigDict(extra="forbid")

    evr: str
    arch: str
    source: str
    repo: str
    sha256: str

    def pin(self) -> Pin:
        """Return its pin in the lock."""
        return Pin(evr=self.evr, arch=self.arch, sha256=self.sha256, source=self.source)


FORMAT = 4
"""The version of the format of the lock."""
_READ = {1, 2, 3, FORMAT}
"""The formats this xcraft reads: 1, without the tables sign and unsigned, 2, without lint, and 3, without root, written
in the current one."""


class LockFormatError(RuntimeError):
    """Raised when the lock has a format of another xcraft."""


class Pin(BaseModel):
    """An upstream binary package on an architecture, its RPM by its SHA-256, which the build keys cover. A table by
    architecture has one for each name: another of the same name, like another architecture of a multilib package, needs
    another format.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    evr: str = Field(pattern=r"^\S+$")
    arch: str = Field(pattern=r"^[a-z0-9_]+$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: str = Field(pattern=r"^\S+$")
    """The name of its source package, whose version the lock has in its sources."""

    @model_validator(mode="before")
    @classmethod
    def _parsed(cls, value: object) -> object:
        """Return the fields of the text of a pin in the lock, <evr> <arch> <sha256> <source>."""
        if not isinstance(value, str):
            return value
        match value.split(" "):
            case [evr, arch, sha256, source]:
                return {"evr": evr, "arch": arch, "sha256": sha256, "source": source}
        msg = f"not a pinned binary package: {value}"
        raise ValueError(msg)

    def __deepcopy__(self, memo: dict[int, object] | None = None) -> Pin:
        """Return the pin itself, frozen: the copies of the lock, which has hundreds, are 10 times quicker."""
        return self

    def text(self) -> str:
        """Return its text in the lock."""
        return f"{self.evr} {self.arch} {self.sha256} {self.source}"


class LockedError(RuntimeError):
    """Raised when --locked forbids changing the lock, the lock of the builds, or the build IDs."""


class Recorded(BaseModel):
    """What builds found, by package, the same on all the architectures but for the entries of some."""

    model_config = ConfigDict(extra="forbid")

    shared: dict[str, list[str]] = {}
    arches: dict[str, dict[str, list[str]]] = {}
    """The entries of the architectures that differ from the shared ones, which they replace."""

    def of(self, arch: str) -> dict[str, list[str]]:
        """Return the entries of `arch`."""
        return self.shared | self.arches.get(arch, {})

    def record(self, arch: str, first: str, name: str, values: list[str]) -> None:
        """Record the `values` of `name` found on `arch`: in the shared entries for `first`, the first architecture of
        the project, and in those of `arch` when they differ, so that the first architecture never gets what another one
        found.
        """
        values = sorted(values)
        if arch == first:
            if values:
                self.shared[name] = values
            else:
                self.shared.pop(name, None)
            # those found the same elsewhere
            for entries in self.arches.values():
                if entries.get(name) == values:
                    entries.pop(name)
        elif values == self.shared.get(name, []):
            self.arches.get(arch, {}).pop(name, None)
        else:
            self.arches.setdefault(arch, {})[name] = values
        self.arches = {a: entries for a, entries in self.arches.items() if entries}

    def set_on(self, arch: str, first: str, arches: list[str], name: str, values: list[str]) -> None:
        """Set the `values` of `name` found on `arch`, keeping those of the other `arches`, even those they took from
        the shared entries, of `first`, the first architecture of the project: the jobs of CI tell each the values they
        found, when they differ, so those set in any order give the same entries.
        """
        found = {a: self.of(a).get(name, []) for a in arches} | {arch: sorted(values)}
        self.shared.pop(name, None)
        for entries in self.arches.values():
            entries.pop(name, None)
        for a in sorted(found, key=lambda a: a != first):  # the shared entry first
            self.record(a, first, name, found[a])

    def record_none(self, arch: str) -> None:
        """Record that nothing is found on `arch` rather than the shared entries: nothing builds there."""
        self.arches[arch] = {name: [] for name in self.shared}
        self.arches = {a: entries for a, entries in self.arches.items() if entries}

    def has(self, names: set[str]) -> bool:
        """Return whether it has entries of any of `names`, on any architecture."""
        return any(n in self.shared or any(n in e for e in self.arches.values()) for n in names)

    def take(self, other: Recorded, names: set[str]) -> None:
        """Take the entries of `names` of `other`, on all the architectures."""
        self.shared |= {n: v for n, v in other.shared.items() if n in names}
        for arch, entries in other.arches.items():
            if taken := {n: v for n, v in entries.items() if n in names}:
                self.arches.setdefault(arch, {}).update(taken)

    def keep(self, names: set[str]) -> None:
        """Keep the entries of `names` only."""
        self.shared = {name: values for name, values in self.shared.items() if name in names}
        self.arches = {
            arch: kept
            for arch, entries in self.arches.items()
            if (kept := {n: v for n, v in entries.items() if n in names})
        }


class Lock(BaseModel):
    """The content of the lock file."""

    model_config = ConfigDict(extra="forbid")

    version: int = FORMAT
    sources: dict[str, str] = {}
    """The version-release of each upstream source package, without the suffixes of an architecture."""
    binaries: dict[str, dict[str, Pin]] = {}
    """The pinned upstream binary packages, by architecture, then by name."""
    image: dict[str, list[str]] = {}
    """The upstream binary packages of the build environment image, by architecture."""
    root: dict[str, list[str]] = {}
    """The upstream binary packages of the root of the image, its chroot, where the builds run, by architecture."""
    roots: Recorded = Recorded()
    """For each package of ours, the upstream binary packages of its build root, but those of the root: with those ours
    replace in its build, see graph.build_deps()."""
    runtime: dict[str, list[str]] = {}
    """The upstream packages of the published repositories, by architecture: what our packages, the extra ones, and the
    installer need."""
    iso: dict[str, list[str]] = {}
    """The upstream packages of the tools making the ISO, besides the image's, by architecture."""
    sign: dict[str, list[str]] = {}
    """The upstream packages of the signing image, besides the image's, by architecture."""
    lint: dict[str, list[str]] = {}
    """The upstream packages of the lint image, besides the image's, by architecture."""
    unsigned: dict[str, list[str]] = {}
    """The upstream packages of the repositories of gpgcheck = false, by architecture, whose signatures are not
    checked."""

    @model_validator(mode="after")
    def _pinned(self) -> Lock:
        """Check that the lists of packages have pinned binary packages only, of locked sources."""
        arches = {
            *self.image, *self.root, *self.roots.arches, *self.runtime, *self.iso, *self.sign, *self.lint,
            *self.unsigned,
        }  # fmt: skip
        if unpinned := sorted(arches - self.binaries.keys()):
            msg = f"these architectures have no pinned binary packages: {', '.join(unpinned)}"
            raise ValueError(msg)
        for arch, pins in self.binaries.items():
            names = {
                *self.image.get(arch, []), *self.root.get(arch, []),
                *(n for names in self.roots.of(arch).values() for n in names),
                *self.runtime.get(arch, []), *self.iso.get(arch, []), *self.sign.get(arch, []),
                *self.lint.get(arch, []), *self.unsigned.get(arch, []),
            }  # fmt: skip
            if missing := sorted(names - pins.keys()):
                msg = f"these binary packages of {arch} aren't pinned in the lock: {', '.join(missing)}"
                raise ValueError(msg)
            if unlocked := sorted({p.source for p in pins.values()} - self.sources.keys()):
                msg = (
                    f"pinned binary packages of {arch} are of source packages that aren't locked: {', '.join(unlocked)}"
                )
                raise ValueError(msg)
        return self


def choose_versions(available: dict[str, dict[str, list[str]]]) -> dict[str, str]:
    """Return the versions to lock of the source packages of `available`, by architecture, oldest first: the latest one
    all the architectures having them have, or else the latest one of the first.
    """
    chosen = {}
    for source in sorted({source for versions in available.values() for source in versions}):
        candidates = [versions[source] for versions in available.values() if versions.get(source)]
        if not candidates:
            continue
        common = set.intersection(*map(set, candidates))
        chosen[source] = next((v for v in reversed(candidates[0]) if v in common), candidates[0][-1])
    return chosen


def lock_path(project: Project) -> Path:
    """Return the lock file of the project."""
    return project.root / "xcraft.lock"


_parsed: dict[Path, tuple[str, Lock]] = {}
"""The last lock parsed of each file, with its content: the commands read it many times, and parsing is slow."""


def _recorded(entries: dict[str, object]) -> dict[str, dict[str, object]]:
    return {
        "shared": {name: values for name, values in entries.items() if isinstance(values, list)},
        "arches": {arch: values for arch, values in entries.items() if isinstance(values, dict)},
    }


def _validate(data: dict[str, object]) -> Lock:
    if isinstance(roots := data.get("roots"), dict):
        data = data | {"roots": _recorded(roots)}
    return Lock.model_validate(data)


def parse_lock(text: str) -> Lock:
    """Return the lock of the content of a lock file, of the format of this xcraft."""
    data = tomllib.loads(text)
    if text and data.get("version") not in _READ:
        msg = (
            f"the lock has the unsupported format {data.get('version')}, so it can't be read: the current format is "
            f"{FORMAT}"
        )
        raise LockFormatError(msg)
    return _validate(data)


def cached_lock(project: Project) -> Lock:
    """Return the lock of the project, empty without one, shared by the callers: not to change."""
    if (text := project.read(path := lock_path(project))) is None:
        return Lock()
    if (cached := _parsed.get(path)) is None or cached[0] != text:
        _parsed[path] = cached = text, parse_lock(text)
    return cached[1]


def load_lock(project: Project) -> Lock:
    """Return a copy of the lock of the project, empty without one, which the callers may change."""
    return cached_lock(project).model_copy(deep=True)


def _array(items: list[str]) -> str:
    return "[\n" + "".join(f"    {json.dumps(item)},\n" for item in items) + "]" if items else "[]"


def _entries(lock: Lock) -> set[str]:
    """Return the entries of `lock`, like roots.qemu pixman, to show what changes."""
    return {
        *(f"sources {name}-{version}" for name, version in lock.sources.items()),
        *(f"binaries.{arch} {name}-{pin.text()}" for arch, pins in lock.binaries.items() for name, pin in pins.items()),
        *(
            f"roots{f'.{arch}' if arch else ''}.{package} {value}"
            for arch, entries in [("", lock.roots.shared), *lock.roots.arches.items()]
            for package, values in entries.items()
            for value in values or ["(none)"]
        ),
        *(f"{field}.{arch} {name}" for field in ("image", "root", "runtime", "iso", "sign", "lint", "unsigned")
          for arch, names in getattr(lock, field).items() for name in names),
    }  # fmt: skip


def _tables(name: str, entries: dict[str, list[str]], comment: str = "") -> list[str]:
    return [
        "",
        f"[{name}]{f'  # {comment}' if comment else ''}",
        *(f"{json.dumps(key)} = {_array(sorted(values))}" for key, values in sorted(entries.items())),
    ]


def save_lock(project: Project, lock: Lock) -> None:
    """Write the lock of the project, with one line per package for readable diffs, or fail when the project is frozen
    and it changes.
    """
    if project.frozen:
        if differences := changes(_entries(load_lock(project)), _entries(lock)):
            msg = f"the lock would change, but --locked forbids it: {', '.join(differences)}"
            raise LockedError(msg)
        return
    lines = [
        "# written by xcraft: the versions of the upstream packages, for all the architectures",
        "",
        f"version = {FORMAT}",
    ]
    lines += ["", "[sources]"]
    lines += [f"{json.dumps(name)} = {json.dumps(version)}" for name, version in sorted(lock.sources.items())]
    for arch, pins in sorted(lock.binaries.items()):
        lines += ["", f"[binaries.{arch}]  # <evr> <arch> <sha256> <source>"]
        lines += [f"{json.dumps(name)} = {json.dumps(pin.text())}" for name, pin in sorted(pins.items())]
    lines += _tables("roots", lock.roots.shared, "the upstream binary packages of the build roots, but the root's")
    for arch, entries in sorted(lock.roots.arches.items()):
        lines += _tables(f"roots.{arch}", entries)
    lines += _tables("image", lock.image, "the upstream binary packages of the build environment image")
    lines += _tables("root", lock.root, "the upstream binary packages of the root of the image, where the builds run")
    lines += _tables("runtime", lock.runtime, "the upstream binary packages of the published repositories")
    lines += _tables("iso", lock.iso, "the upstream binary packages of the tools making the ISO, but the image's")
    lines += _tables("sign", lock.sign, "the upstream binary packages of the signing image, but the image's")
    lines += _tables("lint", lock.lint, "the upstream binary packages of the lint image, but the image's")
    lines += _tables("unsigned", lock.unsigned, "the pinned packages of the repositories of gpgcheck = false")
    parse_lock(text := "\n".join(lines) + "\n")  # rather than write one no command could read
    project.write(lock_path(project), text)
