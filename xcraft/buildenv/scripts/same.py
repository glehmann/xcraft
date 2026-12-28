"""Write as JSON the differences between two builds of a package, an empty list when they are the same.

Run with the rpm python API: ``same.py <output> <dir> <suffix> <dir> <suffix> <label-a> <label-b>``, each
directory with the RPMs and the source RPM of one build, of the release suffix, %autorev, given. The builds are the
same with:

- the same packages, by name and architecture;
- the same files: path, SHA-256, mode, owner, group, flags, link target, device, capabilities, language and what
  rpm -V verifies of it, not their times;
  and the same groups of hard links, by their paths, not their inode numbers;
- the same dependencies, with the release suffix of the build replaced in those on what the build provides only, by
  name and version, like its packages, config(<name>) or the python3.12-<name> of python3-<name>, and in the Obsoletes
  of its epoch-version-release, like those of packages renamed: a requirement on another build of a dependency is a
  difference. Not those rpm adds for the ~ or ^ of a release;
- the same scriptlets and triggers, with their interpreters, flags, conditions and priorities, and the release suffix
  of the build replaced in the name-version-releases of its packages, and in the versions of the triggers on what it
  provides: not in the references to other packages, or other paths, which have the same.

The rest is ignored: the release, the build time and host, and the signatures and digests of the headers and payloads.
"""

import json
import re
import sys
from pathlib import Path

import rpm

FILES = ["FILENAMES", "FILEDIGESTS", "FILEMODES", "FILEUSERNAME", "FILEGROUPNAME", "FILEFLAGS", "FILELINKTOS"]
FILES += ["FILERDEVS", "FILECAPS", "FILELANGS", "FILEVERIFYFLAGS"]
DEPS = ["REQUIRE", "PROVIDE", "CONFLICT", "OBSOLETE", "RECOMMEND", "SUGGEST", "SUPPLEMENT", "ENHANCE", "ORDER"]
SCRIPTS = ["PREIN", "POSTIN", "PREUN", "POSTUN", "PRETRANS", "POSTTRANS", "PREUNTRANS", "POSTUNTRANS", "VERIFYSCRIPT"]
SCRIPTS += [f"{s}{t}" for s in SCRIPTS for t in ("PROG", "FLAGS")]
TRIGGERS = [
    f"{kind}TRIGGER{t}"
    for kind in ("", "FILE", "TRANSFILE")
    for t in ("SCRIPTS", "SCRIPTPROG", "SCRIPTFLAGS", "NAME", "VERSION", "FLAGS", "INDEX")
]
TRIGGERS += ["FILETRIGGERPRIORITIES", "TRANSFILETRIGGERPRIORITIES"]

RELEASED = {"rpmlib(TildeInVersions)", "rpmlib(CaretInVersions)"}
"""The requirements rpm adds for a ~ or a ^ in the release, like the suffixes of the development builds."""

ts = rpm.TransactionSet()
ts.setVSFlags(-1)  # no checks: the builds were checked already


def _tag(h: rpm.hdr, name: str) -> list[str | int]:
    t = getattr(rpm, f"RPMTAG_{name}", None)
    value = None if t is None else h[t]
    if value is None or value in (b"", ""):
        return []
    return [
        v.decode(errors="replace") if isinstance(v, bytes) else v
        for v in (value if isinstance(value, list) else [value])
    ]


def _headers(directory: Path) -> dict[str, rpm.hdr]:
    """Return the headers of the packages of `directory`, by name and architecture, the source one as <name>.src."""
    found = {}
    for path in sorted(directory.rglob("*.rpm")):
        with path.open("rb") as f:
            h = ts.hdrFromFdno(f.fileno())
        found[f"{h[rpm.RPMTAG_NAME]}.{'src' if h[rpm.RPMTAG_SOURCEPACKAGE] else h[rpm.RPMTAG_ARCH]}"] = h
    return found


def _replaced(suffix: str, values: list[str | int]) -> list[str | int]:
    """Return `values` with the release `suffix` replaced, where it is not followed by more of a release."""
    pattern = re.compile(re.escape(suffix) + r"(?![0-9~^])")
    return [pattern.sub("%{autorev}", v) if isinstance(v, str) else v for v in values]


def _scripts(h: rpm.hdr, suffix: str, nvrs: set[str], own: set[tuple[str, str]]) -> list[list[str | int]]:
    """Return the scriptlets and triggers of `h`, see SCRIPTS and TRIGGERS, with the release `suffix` replaced in the
    name-version-releases `nvrs` of the packages of its build, and in the versions of the triggers on the capabilities
    `own`, by name and version.
    """
    nvr = re.compile(f"(?<![\\w.+~^-])({'|'.join(map(re.escape, sorted(nvrs, key=len, reverse=True)))})(?![\\w+~^])")
    scripts = {
        n: [nvr.sub(lambda m: str(_replaced(suffix, [m[1]])[0]), v) if isinstance(v, str) else v for v in _tag(h, n)]
        for n in SCRIPTS + TRIGGERS
    }
    for kind in ("", "FILE", "TRANSFILE"):
        names, versions = _tag(h, f"{kind}TRIGGERNAME"), _tag(h, f"{kind}TRIGGERVERSION")
        scripts[f"{kind}TRIGGERVERSION"] = [
            _replaced(suffix, [v])[0] if (n, v) in own else v for n, v in zip(names, versions, strict=False)
        ]
    return [scripts[n] for n in SCRIPTS + TRIGGERS]


def _deps(h: rpm.hdr, suffix: str, own: set[tuple[str, str]], evrs: set[str], kind: str) -> list[tuple[str | int, ...]]:
    """Return the dependencies `kind` of `h`, with the release `suffix` replaced in those on the capabilities `own`, by
    name and version, and in the Obsoletes of an epoch-version-release of `evrs`, but those rpm adds for the characters
    of a release, like the ~ of a development build, see RELEASED.
    """
    names, flags, versions = (_tag(h, f"{kind}{t}") for t in ("NAME", "FLAGS", "VERSION"))
    return [
        (n, f, _replaced(suffix, [v])[0] if (n, v) in own or (kind == "OBSOLETE" and v in evrs) else v)
        for n, f, v in zip(names, flags, versions, strict=True)
        if n not in RELEASED
    ]


def _provided(headers: dict[str, rpm.hdr]) -> set[tuple[str, str]]:
    """Return the capabilities the packages of a build provide, by name and version."""
    return {
        (str(n), str(v))
        for h in headers.values()
        for n, v in zip(_tag(h, "PROVIDENAME"), _tag(h, "PROVIDEVERSION"), strict=True)
    }


def _files(h: rpm.hdr) -> dict[str, tuple[str | int | None, ...]]:
    """Return the attributes of the files of `h`, see FILES, by path."""
    paths = _tag(h, "FILENAMES")
    return dict(
        zip(map(str, paths), zip(*(_tag(h, n) or [None] * len(paths) for n in FILES), strict=True), strict=True)
    )


def _hard_links(h: rpm.hdr) -> set[tuple[str, ...]]:
    """Return the groups of the paths of the files of `h` which are hard links to the same file."""
    groups: dict[str | int, list[str]] = {}
    for path, inode in zip(_tag(h, "FILENAMES"), _tag(h, "FILEINODES"), strict=True):
        groups.setdefault(inode, []).append(str(path))
    return {tuple(sorted(paths)) for paths in groups.values() if len(paths) > 1}


def _differences(
    a: rpm.hdr,
    b: rpm.hdr,
    labels: tuple[str, str],
    suffixes: tuple[str, str],
    own: tuple[set[tuple[str, str]], set[tuple[str, str]]],
    evrs: tuple[set[str], set[str]],
    nvrs: tuple[set[str], set[str]],
) -> list[str]:
    files = _files(a), _files(b)
    differences = [
        f"{path}: only in {labels[1] if fa is None else labels[0]}"
        if fa is None or fb is None
        else f"{path}: {', '.join(n for n, x, y in zip(FILES, fa, fb, strict=True) if x != y)}"
        for path in sorted(files[0].keys() | files[1].keys())
        if (fa := files[0].get(path)) != (fb := files[1].get(path))
    ]
    links = _hard_links(a), _hard_links(b)
    differences += [
        f"hard links: {' '.join(g)} only in {labels[0] if g in links[0] else labels[1]}"
        for g in sorted(links[0] ^ links[1])
    ]
    for kind in DEPS:
        deps = set(_deps(a, suffixes[0], own[0], evrs[0], kind)), set(_deps(b, suffixes[1], own[1], evrs[1], kind))
        differences += [
            f"{kind.lower()}: {' '.join(map(str, d))} only in {labels[0] if d in deps[0] else labels[1]}"
            for d in sorted(deps[0] ^ deps[1])
        ]
    scripts = _scripts(a, suffixes[0], nvrs[0], own[0]), _scripts(b, suffixes[1], nvrs[1], own[1])
    differences += [n.lower() for n, x, y in zip(SCRIPTS + TRIGGERS, *scripts, strict=True) if x != y]
    return differences


def main() -> None:
    """Compare the builds of the command line."""
    output, a, suffix_a, b, suffix_b, label_a, label_b = sys.argv[1:]
    headers = _headers(Path(a)), _headers(Path(b))
    own = _provided(headers[0]), _provided(headers[1])
    evrs = ({h[rpm.RPMTAG_EVR] for h in headers[0].values()}, {h[rpm.RPMTAG_EVR] for h in headers[1].values()})
    nvrs = ({h[rpm.RPMTAG_NVR] for h in headers[0].values()}, {h[rpm.RPMTAG_NVR] for h in headers[1].values()})
    differences = [
        f"{key}: only in {label_a if key in headers[0] else label_b}"
        for key in sorted(headers[0].keys() ^ headers[1].keys())
    ]
    differences += [
        f"{key}: {d}"
        for key in sorted(headers[0].keys() & headers[1].keys())
        for d in _differences(
            headers[0][key], headers[1][key], (label_a, label_b), (suffix_a, suffix_b), own, evrs, nvrs
        )
    ]
    Path(output).write_text(json.dumps(differences))


if __name__ == "__main__":
    main()
