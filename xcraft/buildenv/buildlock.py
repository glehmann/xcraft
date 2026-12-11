"""The lock of the builds: ``xcraft.builds``, the build ID of each package of ours, and what its builds found that its
spec does not say, which the resolution of the build roots needs before building, see docs/lock-design.md.

One file, by package, for plain line-based merges: each line starts with the name of its package, after a comment line
with it, and the lines of a package end with a blank line, so that the changes of different packages are never next to
each other.
"""

from __future__ import annotations

import json
import re
import tomllib
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from xcraft import branches
from xcraft.buildenv.lock import Recorded
from xcraft.process import changes

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.packages import Binary, Package
    from xcraft.project import Project

FIELDS = ("buildrequires", "requires", "provides")
"""What the builds record: by package, its dynamic BuildRequires; by binary package, the packages the requirements rpm
generated for it resolve to, and the capabilities rpm generated for it that a spec of ours requires."""
_HEADER = "# written by xcraft: the builds of our packages, and what they found that the specs do not say\n"


Reused = Literal["identical", "manual"]
"""How a reused build is accepted, see BuildId.reused."""
_BUILD = re.compile(r"(\d+)(?:\.(\d+))?(?:\.0\.([a-z][a-z0-9]*)\.(\d+))?")
"""A build number of xcraft.builds, see BuildId.build."""


class BuildId(BaseModel):
    """The build ID of a package."""

    number: int = Field(ge=0)
    sub: int = Field(default=0, ge=0)
    """The number of a build of a maintenance branch, after the number of the release it forks from: +b<n>.<sub>,
    between +b<n> and +b<n+1>. 0 for the other builds."""
    key: str = Field(pattern=r"^[0-9a-f]{64}$")
    """The build key, the same on all the architectures."""
    accepts: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    """The build key a reused build is accepted for, the current one: an equivalence, chosen with xcraft reuse, or found
    by a build making it again, see `reused`."""
    reused: Reused | None = None
    """How a reused build is accepted, with `accepts`: ``identical``, made again the same by a build of the current
    inputs, see xcraft.builds.scheduler; ``manual``, chosen with xcraft reuse, a human decision, or of before it was
    recorded."""
    evr: str | None = None
    """The epoch-version-release of the package, without %dist: the numbers start again at 1 when it goes up. None for
    the build IDs given before it was recorded."""
    preview: str | None = Field(default=None, pattern=branches.PREVIEW_NAME)
    """The name of the preview line of a build of a preview, numbered +b<n>.0.<preview>.<counter> after the main
    branch's build +b<n>, or +b<n>.<sub>, see docs/preview-design.md. None for the other builds."""
    counter: int = Field(default=0, ge=0)
    """The counter of the build of a preview, from 1 on each build of the main branch; 0 for the other builds."""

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
        return self

    @property
    def build(self) -> int | str:
        """Return its number, as in the release suffix, +b<build>, and in xcraft.builds: ``42``, ``"42.1"``, or
        ``"42.0.qcow2.3"`` for a preview's.
        """
        number = f"{self.number}.{self.sub}" if self.sub else self.number
        return f"{number}.0.{self.preview}.{self.counter}" if self.preview else number

    @property
    def order(self) -> tuple[int, int, int]:
        """Return what its number sorts by."""
        return self.number, self.sub, self.counter

    def text(self) -> str:
        """Return it on one line: ``<number> <key>``, and ``accepts <key> (<reused>)`` for a reused build."""
        return f"{self.build} {self.key}" + (f" accepts {self.accepts} ({self.reused})" if self.accepts else "")

    def matches(self, key: str) -> bool:
        """Return whether a package of build `key` has this build ID: built from it, or reusing it for it."""
        return key in (self.key, self.accepts)

    def same(self, other: BuildId | None) -> bool:
        """Return whether `other` is the same build: of the same number and key."""
        return other is not None and (self.order, self.preview, self.key) == (other.order, other.preview, other.key)


class Builds(BaseModel):
    """The content of the lock of the builds."""

    model_config = ConfigDict(extra="forbid")

    ids: dict[str, BuildId] = {}
    buildrequires: Recorded = Recorded()
    """For each package of ours with dynamic BuildRequires, those requirements."""
    requires: Recorded = Recorded()
    """For each binary package of ours, the packages its requirements generated by rpm resolve to."""
    provides: Recorded = Recorded()
    """For each binary package of ours, the capabilities generated by rpm that a spec of ours requires, but those its
    spec declares, with its EVR, or its version, as %{evr}, or %{version}."""


def builds_path(project: Project) -> Path:
    """Return the lock of the builds of the project."""
    return project.root / "xcraft.builds"


def _package(line: str) -> str:
    """Return the package of a line of the file, or of its comment line."""
    if line.startswith("# "):
        return line[2:]
    return (
        TypeAdapter(str).validate_json(line[: line.index('"', 1) + 1])
        if line.startswith('"')
        else line.split(".", 1)[0]
    )


def _conflicts(text: str) -> tuple[list[str], set[str]]:
    """Return the lines of `text` out of its merge conflicts, git's or jj's, and the packages of the lines in them."""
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
    """Return the lock of the builds of the content of its file, without the packages of its merge conflicts: update()
    of xcraft.builds.buildid gives their build IDs again, and their builds what they record.
    """
    builds = Builds()
    for package, entries in tomllib.loads(_unconflicted(text)).items():
        if "build" in entries:
            if not (m := _BUILD.fullmatch(str(entries["build"]))):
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
            )
        for arch, found in [
            ("", entries),
            *((a, v) for a, v in entries.items() if isinstance(v, dict) and a not in FIELDS),
        ]:
            for field in FIELDS:
                if field in found:
                    recorded = getattr(builds, field)
                    into = recorded.arches.setdefault(arch, {}) if arch else recorded.shared
                    into.update({package: found[field]} if field == "buildrequires" else found[field])
    return builds


def load_builds(project: Project) -> Builds:
    """Return the lock of the builds of the project, empty when there is none yet."""
    return parse_builds(text) if (text := project.read(builds_path(project))) is not None else Builds()


def _parsed(project: Project) -> dict[str, dict[str, Package]]:
    """Return the packages of the project as parsed for each architecture, with those it parsed already."""
    return {p.arch: (project if p.platform == project.platform else p).parsed for p in project.all_platforms()}


def toml_key(name: str) -> str:
    """Return `name` as a key of TOML: bare, or quoted."""
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def render(project: Project, builds: Builds) -> str:
    """Return the content of the file of `builds`, with the records of the binary packages and packages the specs of
    the project have only.
    """
    # the specs parsed only for records of binary packages
    records = any(r.shared or r.arches for r in (builds.requires, builds.provides))
    owners = {
        b.name: name
        for parsed in (_parsed(project) if records else {}).values()
        for name, p in parsed.items()
        for b in p.binaries
    }
    lines: dict[str, list[str]] = {}

    def add(package: str, key: str, value: object) -> None:
        lines.setdefault(package, []).append(f"{toml_key(package)}.{key} = {json.dumps(value)}")

    for name, i in builds.ids.items():
        add(name, "build", i.build)
        add(name, "key", i.key)
        if i.accepts:
            add(name, "accepts", i.accepts)
            add(name, "reused", i.reused)
        if i.evr:
            add(name, "evr", i.evr)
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


_MANUAL = re.compile(r'^\S+\.reused = "manual"\n', re.MULTILINE)
"""The line of a reuse chosen, which those recorded before how it was have not: the same."""


def save_builds(project: Project, builds: Builds) -> None:
    """Write the lock of the builds of the project, when it changes. When the project is `frozen`, fail instead, but
    for the lines of the reuses chosen that those recorded before how it was have not, which mean the same.
    """
    path = builds_path(project)
    current = project.read(path) or ""
    if (text := render(project, builds)) == (current or _HEADER):
        return
    if project.frozen and _MANUAL.sub("", text) == _MANUAL.sub("", current or _HEADER):
        return
    if project.frozen:
        differences = changes(*({line for line in t.splitlines() if line and line[0] != "#"} for t in (current, text)))
        msg = f"the lock of the builds would change, but --locked forbids it: {', '.join(differences)}"
        raise RuntimeError(msg)
    project.write(path, text)


def _recorded_names(project: Project, name: str) -> dict[str, set[str]]:
    """Return the names the records of the package `name` have, by field: its own, and those of its binary packages."""
    binaries = {b.name for parsed in _parsed(project).values() for b in getattr(parsed.get(name), "binaries", [])}
    return {"buildrequires": {name}, "requires": binaries, "provides": binaries}


def unrecorded(project: Project, builds: Builds, names: set[str]) -> set[str]:
    """Return those of the packages `names` `builds` has nothing recorded of: never, or lost with a merge conflict,
    which drops their lines.
    """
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
    """Return the lock of the builds without what drop_gone() drops, None when it has nothing to drop, and the packages
    of its merge conflicts.
    """
    current = project.read(builds_path(project)) or ""
    builds, conflicted = parse_builds(current), _conflicts(current)[1]
    if conflicted and (point := branches.fork_point(project)) and (lost := unrecorded(project, builds, conflicted)):
        forked = branches.git(project, "show", f"{point.commit}:./{builds_path(project).name}") or ""
        take_records(project, builds, parse_builds(forked), lost)
    return builds if render(project, builds) != (current or _HEADER) else None, conflicted


def drop_gone(project: Project) -> None:
    """Drop from the lock of the builds what the builds of packages and binary packages gone recorded, and its merge
    conflicts, whose packages go in `conflicted` of the project, holding the project exclusively only then, for the
    commands only reading the project, like xcraft status during a build.

    The packages of the conflicts left with nothing recorded get what the builds of the main branch recorded, where the
    current branch forks from it: the builds of the main branch they keep, or reuse, have it; the others, numbered
    again, record their own when built. Without it, the build roots would miss what they require, and the keys of the
    packages built against them would change.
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
    """Return the `provides` rpm generated for `binary` to record: but those its spec declares, like its own name, and
    with its EVR, or its version, as %{evr}, or %{version}, so that they only change when what it generates does. An
    epoch 0 is the same as none, which rpm leaves out of what it generates.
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
    """Return the `parsed` packages of `arch`, but those it excludes, with what their builds found in `builds`: the
    requirements and capabilities rpm generated for their binary packages, with their versions, and their dynamic
    BuildRequires.
    """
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
