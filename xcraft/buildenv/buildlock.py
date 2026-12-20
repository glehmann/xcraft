"""Build IDs and dependencies discovered during builds, in xcraft.builds. See docs/lock-design.md.
Package names on each line and blank lines between packages keep unrelated changes apart in line-based merges.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from rich.text import Text

from xcraft import branches
from xcraft.buildenv.lock import LockedError, Recorded
from xcraft.display import COMMAND, hint, messages
from xcraft.process import changes

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.packages import Binary, Package
    from xcraft.project import Project

FIELDS = ("buildrequires", "requires", "provides")
"""What the builds record: by package, its dynamic BuildRequires; by binary package, what its generated requirements
resolve to, and its generated capabilities that a spec of ours requires."""
_HEADER = "# written by xcraft: the builds of our packages, and what they found that the specs do not say\n"


Reused = Literal["identical", "manual"]
"""How a reused build is accepted, see BuildId.reused."""
BUILD = re.compile(r"(\d+)(?:\.(\d+))?(?:\.0\.([a-z][a-z0-9]*)\.(\d+))?")
"""A build number of xcraft.builds, see BuildId.build."""


class BuildId(BaseModel):
    """The build ID of a package."""

    number: int = Field(ge=0)
    sub: int = Field(default=0, ge=0)
    """The number of a build of a maintenance branch, after the number of its release: +b<n>.<sub>, between +b<n> and
    +b<n+1>. 0 for the other builds."""
    key: str = Field(pattern=r"^[0-9a-f]{64}$")
    """The build key, the same on all the architectures."""
    accepts: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    """The current build key a reused build is accepted for: an equivalence, chosen with xcraft reuse, or found by a
    build making it again."""
    reused: Reused | None = None
    """How a reused build is accepted: identical, made again the same by a build of the current inputs, or manual,
    chosen with xcraft reuse, a human decision, or recorded before how it was."""
    evr: str | None = None
    """The epoch-version-release of the package, without %dist: the numbers start again at 1 when it goes up. None for
    the build IDs given before it was recorded."""
    preview: str | None = Field(default=None, pattern=branches.PREVIEW_NAME)
    """The preview line of a build of a preview, numbered +b<n>.0.<preview>.<counter> after the main branch's build, see
    docs/preview-design.md."""
    counter: int = Field(default=0, ge=0)
    """The counter of the build of a preview, from 1 on each build of the main branch."""
    restored_from: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    """The commit of the main branch whose build ID this is, restored with xcraft reuse --from: an older build, below
    the highest number of its epoch-version-release, see docs/build-numbering-design.md."""

    @model_validator(mode="after")
    def _numbered(self) -> BuildId:
        if not self.number and not self.sub and not self.preview:
            msg = "the build number 0 (+b0) is only for a maintenance build, numbered 0.<sub>, or a preview's"
            raise ValueError(msg)
        if bool(self.preview) != bool(self.counter):
            msg = "a build of a preview needs both its name and its counter, and the others neither"
            raise ValueError(msg)
        if self.reused and not self.accepts:
            msg = "a reused build needs accepts, the current build key accepted for the reuse"
            raise ValueError(msg)
        if self.accepts and not self.reused:
            self.reused = "manual"  # the safe side, for those of before it was recorded
        if self.restored_from and (self.sub or self.preview):
            msg = "a restored build is one of the main branch, numbered +b<n>"
            raise ValueError(msg)
        return self

    @property
    def build(self) -> int | str:
        """Return its number, as in +b<build> and xcraft.builds: 42, "42.1", or "42.0.qcow2.3"."""
        number = f"{self.number}.{self.sub}" if self.sub else self.number
        return f"{number}.0.{self.preview}.{self.counter}" if self.preview else number

    @property
    def order(self) -> tuple[int, int, int]:
        """Return what its number sorts by."""
        return self.number, self.sub, self.counter

    def text(self) -> str:
        """Return it on one line: <number> <key>, and accepts <key> (<reused>) for a reused build."""
        restored = f" restored from {self.restored_from}" if self.restored_from else ""
        return (
            f"{self.build} {self.key}" + (f" accepts {self.accepts} ({self.reused})" if self.accepts else "") + restored
        )

    def entries(self) -> dict[str, object]:
        """Return its settings in xcraft.builds, by name."""
        reused = {"accepts": self.accepts, "reused": self.reused} if self.accepts else {}
        restored = {"restored_from": self.restored_from} if self.restored_from else {}
        return {"build": self.build, "key": self.key, **reused, **({"evr": self.evr} if self.evr else {}), **restored}

    def matches(self, key: str) -> bool:
        """Return whether a package of build `key` has this build ID: built from it, or reusing it for it."""
        return key in (self.key, self.accepts)

    def same(self, other: BuildId | None) -> bool:
        """Return whether `other` is the same build, of the same number and key."""
        return other is not None and (self.order, self.preview, self.key) == (other.order, other.preview, other.key)


class Builds(BaseModel):
    """The content of the lock of the builds."""

    model_config = ConfigDict(extra="forbid")

    ids: dict[str, BuildId] = {}
    history: dict[str, dict[str, str]] = {}
    """For each package, removed ones too, the highest build number of the line, like "42.1", by epoch-version-release
    without %dist: of those its build ID doesn't have, the other epoch-version-releases, or a higher number than its
    own. See docs/build-numbering-design.md."""
    buildrequires: Recorded = Recorded()
    """For each package of ours with dynamic BuildRequires, those requirements."""
    requires: Recorded = Recorded()
    """For each binary package of ours, the packages its generated requirements resolve to."""
    provides: Recorded = Recorded()
    """For each binary package of ours, its generated capabilities that a spec of ours requires, but those its spec
    declares, with its EVR or version as %{evr} or %{version}."""


def builds_path(project: Project) -> Path:
    """Return the lock of the builds of the project."""
    return project.root / "xcraft.builds"


def _package(line: str) -> str:
    if line.startswith("# "):
        return line[2:]
    return (
        TypeAdapter(str).validate_json(line[: line.index('"', 1) + 1])
        if line.startswith('"')
        else line.split(".", 1)[0]
    )


def _conflicts(text: str) -> tuple[list[str], set[str]]:
    """Return the lines of `text` out of its merge conflicts, git's or jj's, and the packages in them."""
    kept: list[str] = []
    conflicted: set[str] = set()
    inside = False
    for line in text.splitlines():
        if line.startswith("<<<<<<<"):
            inside = True
        elif line.startswith(">>>>>>>"):
            inside = False
        elif not inside:
            kept.append(line)
        elif not re.match(r"([=|%+\\-])\1{6}", line) and (line := line.lstrip("+- ")):
            conflicted.add(_package(line))
    return kept, conflicted


def _unconflicted(text: str) -> str:
    """Return `text` without its merge conflicts, and the lines of their packages."""
    kept, conflicted = _conflicts(text)
    return "\n".join(line for line in kept if not line or _package(line) not in conflicted)


def parse_builds(text: str) -> Builds:
    """Return the lock of the builds of `text`, without the packages of its merge conflicts: the build IDs and the
    builds give them again.
    """
    builds = Builds()
    for package, entries in tomllib.loads(_unconflicted(text)).items():
        for evr, build in entries.get("previous", {}).items():
            if not BUILD.fullmatch(str(build)):
                msg = f"the previous build number of {package} {evr} is malformed: {build}"
                raise ValueError(msg)
            builds.history.setdefault(package, {})[evr] = str(build)
        if "build" in entries:
            if not (m := BUILD.fullmatch(str(entries["build"]))):
                msg = f"the build number of {package} is malformed: {entries['build']}"
                raise ValueError(msg)
            builds.ids[package] = BuildId(
                number=int(m[1]),
                sub=int(m[2] or 0),
                preview=m[3],
                counter=int(m[4] or 0),
                key=entries["key"],
                accepts=entries.get("accepts"),
                reused=entries.get("reused"),
                evr=entries.get("evr"),
                restored_from=entries.get("restored_from"),
            )
        for arch, found in [
            ("", entries),
            *((a, v) for a, v in entries.items() if isinstance(v, dict) and a not in (*FIELDS, "previous")),
        ]:
            for field in FIELDS:
                if field in found:
                    recorded = getattr(builds, field)
                    into = recorded.arches.setdefault(arch, {}) if arch else recorded.shared
                    into.update({package: found[field]} if field == "buildrequires" else found[field])
    return builds


def load_builds(project: Project) -> Builds:
    """Return the lock of the builds of the project, empty when there is none yet."""
    if (text := project.read(path := builds_path(project))) is None:
        return Builds()
    try:
        return parse_builds(text)
    except tomllib.TOMLDecodeError as e:
        msg = f"{path.name} isn't valid TOML, so it can't be read: {e}"
        raise ValueError(msg) from e


def _parsed(project: Project) -> dict[str, dict[str, Package]]:
    return {p.arch: (project if p.platform == project.platform else p).parsed for p in project.all_platforms()}


def toml_key(name: str) -> str:
    """Return `name` as a key of TOML: bare, or quoted."""
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def _broken_owners(project: Project, broken: set[str]) -> dict[str, str]:
    """Return the packages of the binary packages the lock of the builds of the project has records of, for the
    `broken` packages only.
    """
    keys = {toml_key(name): name for name in broken}
    return {
        json.loads(m[2]): keys[m[1]]
        for line in ((project.read(builds_path(project)) or "").splitlines() if broken else [])
        if (m := _RECORD.match(line)) and m[1] in keys
    }


def render(project: Project, builds: Builds) -> str:
    """Return the text of `builds`, with the records of the packages the specs of the project have only. Those of the
    specs that cannot be parsed, whose binary packages are unknown, are kept as the lock has them: a spec broken for a
    while, like during a merge, would lose what the builds of the other architectures recorded.
    """
    # the specs parsed only for records of binary packages
    records = any(r.shared or r.arches for r in (builds.requires, builds.provides))
    parsed = _parsed(project) if records else {}
    broken = {name for packages in parsed.values() for name, p in packages.items() if p.error}
    owners = _broken_owners(project, broken) | {
        b.name: name for packages in parsed.values() for name, p in packages.items() for b in p.binaries
    }
    lines: dict[str, list[str]] = {}

    def add(package: str, key: str, value: object) -> None:
        lines.setdefault(package, []).append(f"{toml_key(package)}.{key} = {json.dumps(value)}")

    for name, i in builds.ids.items():
        for key, value in i.entries().items():
            add(name, key, value)
    for name, evr, build in ((n, e, b) for n, previous in builds.history.items() for e, b in previous.items()):
        add(name, f"previous.{json.dumps(evr)}", int(build) if build.isdigit() else build)
    arches = sorted({a for field in FIELDS for a in getattr(builds, field).arches})
    for arch in ["", *arches]:
        for field in FIELDS:
            recorded = getattr(builds, field)
            for name, values in sorted((recorded.arches.get(arch, {}) if arch else recorded.shared).items()):
                key = f"{arch}.{field}" if arch else field
                if field == "buildrequires" and name in project.package_dirs:
                    add(name, key, values)
                elif field != "buildrequires" and name in owners:
                    add(owners[name], f"{key}.{json.dumps(name)}", values)
    return _HEADER + "".join(
        f"\n# {package}\n" + "".join(f"{line}\n" for line in lines[package]) for package in sorted(lines)
    )


_RECORD = re.compile(r'^("[^"]+"|[A-Za-z0-9_-]+)\.(?:[A-Za-z0-9_]+\.)?(?:requires|provides)\.("[^"]+") = ')
"""A line of what the build of a package recorded for one of its binary packages: the key of the package, and the
name of the binary package, quoted."""

_MANUAL = re.compile(r'^\S+\.reused = "manual"\n', re.MULTILINE)
"""The line of a chosen reuse, which those recorded before how it was have not: the same."""


def save_builds(project: Project, builds: Builds, *, found: bool = False) -> None:
    """Write the lock of the builds when it changes, or, when the project is frozen, fail, but for the lines of chosen
    reuses that those recorded before how it was have not, which mean the same. What a build `found` is kept in memory
    instead, see _defer(): not the other changes, like the records of the packages gone.
    """
    path = builds_path(project)
    current = project.read(path) or ""
    if (text := render(project, builds)) == (current or _HEADER):
        return
    if project.frozen and _MANUAL.sub("", text) == _MANUAL.sub("", current or _HEADER):
        return
    if project.frozen:
        if not found or parse_builds(current).ids != parse_builds(text).ids:
            differences = changes(
                *({line for line in t.splitlines() if line and line[0] != "#"} for t in (current, text))
            )
            msg = f"the lock of the builds would change, but --locked forbids it: {', '.join(differences)}"
            raise LockedError(msg)
        _defer(project, path, text)
        return
    project.write(path, text)


_deferred: dict[Path, tuple[Project, set[str]]] = {}
"""The projects whose dependencies, which the builds found, differ from their lock of the builds, with --locked, and the
architectures they were found on: kept in memory, for the builds to go on, and shown later, see report_deferred()."""


def _defer(project: Project, path: Path, text: str) -> None:
    """Keep `text`, the lock of the builds with what the builds found, in memory only, as --locked forbids changing it:
    the builds go on with it, and report_deferred() shows how it differs.
    """
    if text == (path.read_text() if path.exists() else _HEADER):
        project.written.pop(path, None)
        _deferred.pop(project.root, None)
    else:
        project.written[path] = text
        _deferred.setdefault(project.root, (project, set()))[1].add(project.arch)


_HEADINGS = {
    "buildrequires": "The dynamic BuildRequires of {}:",
    "requires": "The generated requirements of {} resolve to:",
    "provides": "The generated provides of {} to record:",
}
"""The heading of the changes of the records of each field, of a package or a binary package: what changes in
xcraft.builds, rather than in the package, like a requirement now declared by its spec, and so no longer recorded."""

_INLINE = 60
"""The length of the values of a change shown on its line, at most: longer ones go on lines of their own."""


def _change(word: str, values: list[str]) -> list[str]:
    """Return the lines of the `values` added or removed, after `word`: now, or no longer."""
    if len(joined := ", ".join(values)) <= _INLINE:
        return [f"  {word}: {joined}"]
    return [f"  {word}:", *(f"    {v}" for v in values)]


@dataclass
class Differences:
    """How the dependencies of a package on an architecture differ from the lock of the builds."""

    package: str
    arch: str
    lines: list[str] = dataclasses.field(default_factory=list)
    """The changes, under the heading of their field and name, indented."""
    commands: dict[str, list[str]] = dataclasses.field(default_factory=dict)
    """The arguments of xcraft lock --set that record them, by binary package, or package."""


def differences(project: Project, old: Builds, new: Builds, arches: set[str]) -> list[Differences]:
    """Return how the dependencies of `new` differ from those of `old` on `arches`, by package and architecture."""
    owners = {b.name: n for packages in _parsed(project).values() for n, p in packages.items() for b in p.binaries}
    found: dict[tuple[str, str], Differences] = {}
    for arch in sorted(arches):
        for kind in FIELDS:
            before, after = getattr(old, kind).of(arch), getattr(new, kind).of(arch)
            for name in sorted(before.keys() | after.keys()):
                if (was := set(before.get(name, []))) == (now := set(after.get(name, []))):
                    continue
                package = name if kind == "buildrequires" else owners.get(name, name)
                differ = found.setdefault((package, arch), Differences(package, arch))
                differ.lines.append(_HEADINGS[kind].format(name))
                for word, values in (("now", sorted(now - was)), ("no longer", sorted(was - now))):
                    differ.lines += _change(word, values) if values else []
                differ.commands.setdefault(name, []).extend(
                    [a for v in sorted(now) for a in (f"--{kind}", v)] or [f"--no-{kind}"]
                )
    return [found[k] for k in sorted(found)]


def report_deferred() -> bool:
    """Show how the dependencies the builds found differ from the lock of the builds, which --locked kept in memory,
    with the error and the commands recording them, and return whether they do: before what --locked must not let
    through, like publishing, or at the end of the command.
    """
    shown: set[str] = set()
    commands: list[str] = []
    for project, arches in [_deferred.pop(root) for root in list(_deferred)]:
        path = builds_path(project)
        if (text := project.written.pop(path, None)) is None:
            continue
        old = parse_builds(path.read_text() if path.exists() else "")
        # only those of the architectures of the builds: the others get the shared entries as they change
        for differ in differences(project, old, parse_builds(text), arches):
            shown.add(differ.package)
            messages.print(
                Text.assemble(("✗ ", "red"), f"{differ.package}: xcraft.builds is out of date on {differ.arch}")
            )
            for line in differ.lines:
                messages.print(Text(f"  {line}"))
            commands += [
                shlex.join(["xcraft", "lock", "--arch", differ.arch, "--set", name, *args])
                for name, args in differ.commands.items()
            ]
    if not shown:
        return False
    them = f"{len(shown)} packages" if len(shown) > 1 else "1 package"
    error = f"xcraft.builds is out of date for {them}, which --locked forbids: "
    messages.print(Text.assemble(("error:", "red"), f" {error}{', '.join(sorted(shown))}"))
    # then the build IDs and the lock, which they change, like the upstream packages of new dynamic BuildRequires
    hint("record them, then update the build IDs and the lock, with:")
    for command in [*commands, "xcraft build --ids"]:
        messages.print(Text.assemble("  ", (command, COMMAND)))
    return True


def set_records(project: Project, name: str, values: dict[str, list[str]]) -> None:
    """Record the `values` of the binary package `name`, or of the package `name` for its dynamic BuildRequires, by
    field, found on the architecture of `project`, keeping those of the other architectures, see Recorded.set_on(): the
    commands of the jobs of CI on all the architectures give the same entries in any order.
    """
    binaries = {b.name for packages in _parsed(project).values() for p in packages.values() for b in p.binaries}
    for kind in values:
        if name not in (project.package_dirs if kind == "buildrequires" else binaries):
            what = "package" if kind == "buildrequires" else "binary package"
            msg = f"{name} is not a {what} of the project, whose {kind} could be recorded"
            raise ValueError(msg)
    arches = [p.arch for p in project.all_platforms()]
    with project.exclusive():
        builds = load_builds(project)
        for kind, recorded in values.items():
            getattr(builds, kind).set_on(project.arch, project.first, arches, name, recorded)
        save_builds(project, builds)


def _recorded_names(project: Project, name: str) -> dict[str, set[str]]:
    binaries = {b.name for parsed in _parsed(project).values() for b in getattr(parsed.get(name), "binaries", [])}
    return {"buildrequires": {name}, "requires": binaries, "provides": binaries}


def unrecorded(project: Project, builds: Builds, names: set[str]) -> set[str]:
    """Return the packages of `names` that `builds` has nothing recorded of, like after a merge conflict."""
    return {
        name
        for name in names
        if not any(getattr(builds, f).has(entries) for f, entries in _recorded_names(project, name).items())
    }


def take_records(project: Project, builds: Builds, forked: Builds, names: set[str]) -> None:
    """Take in `builds` what the builds of the packages `names` recorded in `forked`, another lock of the builds."""
    for name in names:
        for field, entries in _recorded_names(project, name).items():
            getattr(builds, field).take(getattr(forked, field), entries)


def _without_gone(project: Project) -> tuple[Builds | None, set[str]]:
    """Return the lock of the builds without what drop_gone() drops, None without anything to drop, and the packages of
    its merge conflicts.
    """
    current = project.read(builds_path(project)) or ""
    builds, conflicted = parse_builds(current), _conflicts(current)[1]
    if conflicted and (point := branches.fork_point(project)) and (lost := unrecorded(project, builds, conflicted)):
        forked = branches.git(project, "show", f"{point.commit}:./{builds_path(project).name}") or ""
        take_records(project, builds, parse_builds(forked), lost)
    return builds if render(project, builds) != (current or _HEADER) else None, conflicted


def drop_gone(project: Project) -> None:
    """Drop from the lock of the builds the records of the packages gone, and its merge conflicts, whose packages go in
    `conflicted`, holding the project exclusively only then: for the commands only reading it, like xcraft status during
    a build.

    The packages of the conflicts left with nothing recorded get what the builds of the main branch recorded: without
    it, the build roots would miss what they require, and the keys of the packages built against them would change.
    """
    builds, conflicted = _without_gone(project)
    if builds:
        with project.exclusive():  # read again: another command may have changed it meanwhile
            builds, conflicted = _without_gone(project)
            if builds:
                save_builds(project, builds)
    project.conflicted.update(conflicted)


def _version(evr: str) -> str:
    return evr.split(":", 1)[-1].rsplit("-", 1)[0]


def recordable(binary: Binary, provides: list[str]) -> list[str]:
    """Return the `provides` rpm generated for `binary` to record: but those its spec declares, and with its EVR or
    version as %{evr} or %{version}, so that they only change when what it generates does. An epoch 0 is none, which rpm
    leaves out.
    """
    evr = binary.evr.removeprefix("0:")
    declared = {p.replace(" = 0:", " = ") for p in binary.provides}
    placeholders = ((evr, "%{evr}"), (_version(evr), "%{version}"))
    return [
        next((p.removesuffix(v) + macro for v, macro in placeholders if p.endswith(f" = {v}")), p)
        for p in provides
        if p.replace(" = 0:", " = ") not in declared
    ]


def locked_packages(parsed: dict[str, Package], builds: Builds, arch: str) -> dict[str, Package]:
    """Return the `parsed` packages of `arch`, but those it excludes, with what their builds found in `builds`."""
    requires, provides, buildrequires = (getattr(builds, f).of(arch) for f in ("requires", "provides", "buildrequires"))
    packages = {name: package.model_copy(deep=True) for name, package in parsed.items() if not package.excluded}
    for name, package in packages.items():
        package.buildrequires.extend(buildrequires.get(name, []))
        for b in package.binaries:
            b.requires.extend(requires.get(b.name, []))
            b.provides.extend(
                p.replace("%{evr}", b.evr).replace("%{version}", _version(b.evr)) for p in provides.get(b.name, [])
            )
    return packages
