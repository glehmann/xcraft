"""What xcraft asks resolve.py, its `Request`, and what resolve.py answers, its `Answer`, as JSON: see resolve.py.

Imported by the modules of resolve.py, next to it in /xcraft, for their types only.
"""

from typing import NotRequired, TypedDict


class Binary(TypedDict):
    """A binary package of ours, from the spec of its `package`, or its build."""

    name: str
    evr: str
    arch: str
    package: str
    provides: list[str]
    requires: list[str]
    recommends: list[str]
    supplements: list[str]
    conflicts: list[str]
    obsoletes: list[str]


class Build(TypedDict):
    """The build of a package of ours: its BuildRequires, and the binary packages of ours it may get."""

    buildrequires: list[str]
    allowed: list[str]


class Declared(TypedDict):
    """The requirements and capabilities the spec of a binary package of ours declares."""

    requires: list[str]
    provides: list[str]


class Runtime(TypedDict):
    """What the published repositories need, besides ours, see resolve.py."""

    extra: list[str]
    installer: list[str]
    iso: list[str]
    tools: list[str]


class Recorded(TypedDict):
    """The upstream packages the lock records, see resolve.py."""

    image: list[str]
    root: list[str]
    sign: list[str]
    lint: list[str]
    runtime: list[str]
    tools: list[str]
    buildroots: dict[str, list[str]]


class Request(TypedDict):
    """What resolve.py resolves, see resolve.py."""

    arch: str
    suffixes: list[str]
    sources: dict[str, str]
    pins: dict[str, list[str]]
    unchecked: list[str]
    base: list[str]
    image: list[str]
    root: list[str]
    rpms: list[str]
    ours: list[Binary]
    builds: dict[str, Build]
    record: dict[str, Declared]
    wanted: list[str]
    replacing: NotRequired[list[str]]
    """The names of our binary packages, whose upstream packages of the same names ours replace, for the generated
    capabilities to record."""
    versions: list[str]
    recorded: Recorded
    runtime: NotRequired[Runtime]
    sign: NotRequired[list[str]]
    lint: NotRequired[list[str]]
    rpmdb: NotRequired[str | None]


class Pinned(TypedDict):
    """An upstream binary package to pin, see resolve.py."""

    evr: str
    arch: str
    source: str
    repo: str
    sha256: str


class Answer(TypedDict):
    """What resolve.py resolves, see resolve.py: what it starts with, and what it puts in on the way."""

    image: list[str]
    root: list[str]
    buildroots: dict[str, list[str]]
    ours: dict[str, list[str]]
    obsoleted: dict[str, list[str]]
    shadows: dict[str, dict[str, list[str]]]
    errors: dict[str, str]
    requires: dict[str, list[str]]
    provides: dict[str, list[str]]
    runtime_errors: dict[str, str]
    why: dict[str, dict[str, list[str]]]
    packages: NotRequired[dict[str, Pinned]]
    unsigned: NotRequired[list[str]]
    runtime: NotRequired[list[str]]
    tools: NotRequired[list[str]]
    tools_error: NotRequired[str]
    sign: NotRequired[list[str]]
    sign_error: NotRequired[str]
    lint: NotRequired[list[str]]
    lint_error: NotRequired[str]
    republished: NotRequired[list[str]]
    unlocked: NotRequired[list[str]]
    versions: NotRequired[dict[str, list[str]]]
    repos: NotRequired[dict[str, list[str]]]
    sets: NotRequired[dict[str, list[str]]]
    timings: NotRequired[dict[str, float]]
