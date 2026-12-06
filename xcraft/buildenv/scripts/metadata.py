"""The metadata of packages, as dnf and the lock name them: the source packages as locked, the names dependencies
refer to, and the repository of our binary packages, its metadata written from their specs.

Imported by resolve.py, next to it in /xcraft, and by xcraft: it imports none of the modules of resolve.py.
"""

from __future__ import annotations

import gzip
import hashlib
from typing import TYPE_CHECKING
from xml.sax.saxutils import quoteattr

if TYPE_CHECKING:
    from pathlib import Path

    from request import Binary

OPS = {"<": "LT", "<=": "LE", "=": "EQ", ">=": "GE", ">": "GT"}
OURS = ["xcraft-ours", "@commandline"]
"""The repositories of our packages: written from the specs, and built."""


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


def primary(ours: list[Binary]) -> bytes:
    """Return the primary metadata of a repository of our binary packages `ours`, without the packages."""
    packages = []
    for b in ours:
        epoch, _, vr = b["evr"].rpartition(":")
        version, release = vr.rsplit("-", 1)
        deps = "".join(
            f"<rpm:{kind}>{''.join(entry(d) for d in b[kind])}</rpm:{kind}>"
            for kind in ("provides", "requires", "conflicts", "obsoletes", "recommends", "supplements")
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


def write_repo(path: Path, ours: list[Binary]) -> None:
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
