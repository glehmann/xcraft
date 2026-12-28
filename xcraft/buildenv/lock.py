"""Pin one upstream source version across architectures in xcraft.lock, allowing rebuild suffixes like .alma_altarch.
Changing a pin in a build root changes the package's build key. See buildlock for facts known only after building.
"""

from __future__ import annotations

import functools
import json
import re
import tomllib
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator
from rich.markup import escape
from rpm_version import evr_compare

from xcraft.display import console, warn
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
        """Set the `values` of `name` found on `arch`, and keep what the other `arches` have, even what they take from
        the shared entries, those of `first`, the first architecture of the project. Each job of CI tells the values it
        found when they differ: setting them in any order gives the same entries.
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
        kept = Recorded()
        kept.take(self, names)
        self.shared, self.arches = kept.shared, kept.arches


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
    def _pinned(self, info: ValidationInfo) -> Lock:
        """Check that the lists of packages have pinned binary packages only, of locked sources: but on a side of a
        merge conflict, see _merged().
        """
        if info.context and info.context.get("side"):
            return self
        arches = {
            *self.image, *self.root, *self.roots.arches, *self.runtime, *self.iso, *self.sign, *self.lint,
            *self.unsigned,
        }  # fmt: skip
        if unpinned := sorted(arches - self.binaries.keys()):
            msg = f"No binary packages pinned for these architectures: {', '.join(unpinned)}"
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
    for source in sorted({s for versions in available.values() for s, found in versions.items() if found}):
        candidates = [versions[source] for versions in available.values() if versions.get(source)]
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


_MARKER = re.compile(r"(([<>|=%+\\-])\2{6,})(?: .*)?\n?")
"""A marker of a merge conflict, git's or jj's, whatever its style."""
CONFLICT = re.compile(r"^<{7}", re.MULTILINE)
"""The start of a merge conflict."""
_KINDS = {"|": "base", "-": "base", "=": "side", "+": "side", "%": "diff"}
"""The kind of the lines after a marker in a conflict, by its character."""


def _versions(sections: list[tuple[str, list[str]]], kind: str, other: str) -> list[list[str]]:
    """Return the lines of the `sections` of a conflict of `kind`, "side" or "base", with those of the diffs of jj but
    the lines of the `other` one, "-" or "+".
    """
    return [
        [e[1:] if e[0] in " +-" else e for e in lines if e[0] != other] if k == "diff" else lines
        for k, lines in sections
        if k in (kind, "diff")
    ]


def conflict_sides(text: str) -> tuple[str | None, list[str]]:
    """Return the base, None when a conflict has none, and the sides of the merge conflicts of `text`, git's or jj's,
    each with the lines out of the conflicts: one side, `text`, without conflicts.
    """
    base: list[str] | None = []
    sides: list[list[str]] = [[]]
    sections: list[tuple[str, list[str]]] = []
    size = 0  # of the markers of the conflict: git nests the conflicts of the merge bases, with longer ones
    for line in text.splitlines(keepends=True):
        marker = m[1] if (m := _MARKER.fullmatch(line)) and size in (0, len(m[1])) else ""
        if not size and marker[:1] != "<":
            for version in [*sides, *([] if base is None else [base])]:
                version.append(line)
        elif not size:
            sections, size = [("side", list[str]())], len(marker)  # git's first side, or none before a marker of jj
        elif marker[:1] == ">":
            found, bases = _versions(sections, "side", "-"), _versions(sections, "base", "+")
            sides = sides * len(found) if len(sides) == 1 else sides
            sides = [side + lines for side, lines in zip(sides, found, strict=False)]
            base = None if base is None or not bases else base + bases[0]
            size = 0
        elif marker[:1] in _KINDS:
            if sections == [("side", [])] and marker[0] in "%+-":
                sections.clear()
            sections.append((_KINDS[marker[0]], []))
        elif marker[:1] != "\\":  # jj's line saying which side a diff goes to
            sections[-1][1].append(line)
    if size:
        msg = "A merge conflict has no closing marker, so it can't be resolved."
        raise ValueError(msg)
    return None if base is None else "".join(base), ["".join(side) for side in sides]


def _same(sides: list[dict[str, list[str]]], pins: dict[str, dict[str, Pin]]) -> dict[str, list[str]]:
    """Return the packages by architecture that all the `sides` have the same, and `pins` pins."""
    return {
        arch: names
        for arch, names in sides[0].items()
        if all(side.get(arch) == names for side in sides[1:]) and pins.get(arch, {}).keys() >= set(names)
    }


def _root(recorded: Recorded, name: str) -> tuple[list[str] | None, dict[str, list[str]]]:
    """Return the build roots of the package `name` in `recorded`: the shared one, and those of the architectures."""
    return recorded.shared.get(name), {arch: e[name] for arch, e in recorded.arches.items() if name in e}


def _merged(sides: list[Lock]) -> tuple[Lock, dict[str, list[str]]]:
    """Return the merge of the `sides` of a lock, and the versions of the source packages they lock differently, oldest
    first. The merge has the newer version of each source package, and pin, the one xcraft lock --update chose on a
    side. Of the rest, which prepare() resolves again from the pins, it has the entries all the sides have the same,
    of pinned packages: the lines merged without conflicts may have dropped pins a side has entries of.
    """
    newest = functools.cmp_to_key(evr_compare)
    versions: dict[str, list[str]] = {}
    found: dict[str, dict[str, list[Pin]]] = {}
    for side in sides:
        for name, version in side.sources.items():
            versions.setdefault(name, []).append(version)
        for arch, named in side.binaries.items():
            for name, pin in named.items():
                found.setdefault(arch, {}).setdefault(name, []).append(pin)
    pins = {
        arch: {
            name: pin
            for name, all_ in named.items()
            if (pin := max(all_, key=lambda p: newest(p.evr))).source in versions
        }
        for arch, named in found.items()
    }
    first = sides[0].roots
    roots = first.model_copy(deep=True)
    roots.keep({
        name
        for name in {*first.shared, *(n for entries in first.arches.values() for n in entries)}
        if all(_root(side.roots, name) == _root(first, name) for side in sides[1:])
        and all(set(first.of(arch).get(name, [])) <= pins.get(arch, {}).keys() for arch in {*pins, *first.arches})
    })  # fmt: skip
    merged = Lock.model_validate({
        "sources": {name: max(all_, key=newest) for name, all_ in versions.items()},
        "binaries": pins,
        "roots": roots,
        **{
            field: _same([getattr(side, field) for side in sides], pins)
            for field in ("image", "root", "runtime", "iso", "sign", "lint", "unsigned")
        },
    })  # fmt: skip
    differing = {name: sorted(set(all_), key=newest) for name, all_ in versions.items() if len(set(all_)) > 1}
    return merged, differing


def _read(text: str, *, side: bool = False) -> Lock:
    """Return the lock of the content of a lock file without merge conflicts, of the format of this xcraft, or of a side
    of a merge conflict, not checked as a whole, with `side`.
    """
    data = tomllib.loads(text)
    if text and data.get("version") not in _READ:
        msg = (
            f"the lock has the unsupported format {data.get('version')}, so it can't be read: the current format is "
            f"{FORMAT}"
        )
        raise LockFormatError(msg)
    if isinstance(roots := data.get("roots"), dict):
        data["roots"] = _recorded(roots)
    return Lock.model_validate(data, context={"side": side})


def _resolved(text: str) -> tuple[Lock, dict[str, list[str]]] | None:
    """Return the merge of the sides of the merge conflicts of a lock file, see _merged(), None without conflicts."""
    return _merged([_read(side, side=True) for side in sides]) if len(sides := conflict_sides(text)[1]) > 1 else None


def parse_lock(text: str) -> Lock:
    """Return the lock of the content of a lock file, of the format of this xcraft, or the merge of the sides of its
    merge conflicts, see _merged().
    """
    return resolved[0] if (resolved := _resolved(text)) else _read(text)


def cached_lock(project: Project) -> Lock:
    """Return the lock of the project, empty without one, shared by the callers: not to change."""
    if (text := project.read(path := lock_path(project))) is None:
        return Lock()
    if project.frozen and CONFLICT.search(text):
        msg = (
            f"{path.name} has unresolved merge conflicts. --locked prevents changes. "
            "Run xcraft resolve and review the result. This also processes spec conflicts."
        )
        raise LockedError(msg)
    if (cached := _parsed.get(path)) is None or cached[0] != text:
        try:
            _parsed[path] = cached = text, parse_lock(text)
        except tomllib.TOMLDecodeError as e:
            msg = f"{path.name} contains invalid TOML: {e}"
            raise ValueError(msg) from e
    return cached[1]


def resolve_conflicts(project: Project) -> bool:
    """Write the lock of the project without its merge conflicts, as parse_lock() merges them, holding the project
    exclusively, and return whether it had any. The source packages the sides locked in other versions are told.
    """
    if not CONFLICT.search(project.read(lock_path(project)) or ""):
        return False
    with project.exclusive():  # read again: another command may have resolved them meanwhile
        if not (resolved := _resolved(project.read(lock_path(project)) or "")):
            return False
        lock, differing = resolved
        save_lock(project, lock)
    for name, versions in sorted(differing.items()):
        warn(
            f"the sides of the merge locked {escape(name)} in {escape(' and '.join(versions))}, so the newer one is "
            "kept"
        )
    console.print(f"Resolved merge conflicts in {lock_path(project).name}.", markup=False)
    return True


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
            msg = f"xcraft.lock would change. --locked prevents updates: {', '.join(differences)}"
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
