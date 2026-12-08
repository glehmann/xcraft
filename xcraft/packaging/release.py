"""Release bumps, versions and changelog entries in specs, and the specs of the project bumped with them."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from rpm_version import evr_compare

from xcraft import branches, process
from xcraft.display import activity, download_progress
from xcraft.packaging.sources import archive_name, cache_source, read_manifest, write_manifest
from xcraft.packaging.specs import load_packages, main_spec
from xcraft.project import write_atomically

if TYPE_CHECKING:
    from datetime import date
    from pathlib import Path

    from xcraft.packages import Package
    from xcraft.project import Project

_RELEASE_RE = re.compile(r"^Release:[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
_VERSION_RE = re.compile(r"^Version:[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
_MACRO_RE = re.compile(r"%\{[^}]*\}|%\w+")
_CHANGELOG_RE = re.compile(r"^%changelog[ \t]*\n", re.MULTILINE)
_ENTRY_RE = re.compile(r"^%changelog[ \t]*\n(\*.*)$", re.MULTILINE)
"""The first line of the latest changelog entry."""


def _release(spec: str) -> re.Match[str]:
    if not (m := _RELEASE_RE.search(spec)):
        msg = "no Release in the spec"
        raise ValueError(msg)
    return m


def bump_release(spec: str) -> str:
    """Return `spec` with the last number of its Release, outside of macros, incremented: the last part of it between
    dots and macros which is a number.

    That is the XCP-ng part in releases like ``1%{?xsrel}.3%{?dist}``, and not a number in a hash, like in
    ``2.219ab5b``.
    """
    m = _release(spec)
    release = m.group(1)
    outside_macros = _MACRO_RE.sub(lambda macro: "%" * len(macro.group()), release)
    if not (numbers := list(re.finditer(r"(?<![^.%])\d+(?![^.%])", outside_macros))):
        msg = f"no number to bump in Release: {release}"
        raise ValueError(msg)
    n = numbers[-1]
    return f"{spec[: m.start(1) + n.start()]}{int(n.group()) + 1}{spec[m.start(1) + n.end() :]}"


def reset_release(spec: str) -> str:
    """Return `spec` with 1 as its Release, followed by the macros its Release ends with, like ``%{?dist}``."""
    m = _release(spec)
    suffix = re.findall(rf"(?:{_MACRO_RE.pattern})*$", m.group(1))[0]
    return f"{spec[: m.start(1)]}1{suffix}{spec[m.end(1) :]}"


def set_version(spec: str, version: str) -> str:
    """Return `spec` with `version` as its Version, or as the macro its Version is, like ``%{usver}``."""
    if not (m := _VERSION_RE.search(spec)):
        msg = "no Version in the spec"
        raise ValueError(msg)
    if not (macro := re.fullmatch(r"%\{?(\w+)\}?", m.group(1))):
        if "%" in m.group(1):
            msg = f"cannot set a Version made of macros: {m.group(1)}"
            raise ValueError(msg)
        return f"{spec[: m.start(1)]}{version}{spec[m.end(1) :]}"
    definition = re.compile(rf"^%(?:global|define)[ \t]+{macro.group(1)}[ \t]+(\S+)[ \t]*$", re.MULTILINE)
    if len(found := list(definition.finditer(spec))) != 1:
        msg = f"the macro of the Version, {m.group(1)}, must be defined once in the spec"
        raise ValueError(msg)
    return f"{spec[: found[0].start(1)]}{version}{spec[found[0].end(1) :]}"


def bumped(project: Project, spec: Path) -> bool:
    """Return whether the branch of the checkout bumped the release of `spec` already: its latest changelog entry is not
    the one of the branch it forks from. False without that branch, or a changelog there, like for a new package.
    """
    if not (fork := branches.fork_point(project)):
        return False
    path = spec.resolve().relative_to(project.root.resolve()).as_posix()  # the file of a link
    forked = branches.git(project, "show", f"{fork.commit}:./{path}") or ""
    return bool((was := _ENTRY_RE.search(forked)) and (now := _ENTRY_RE.search(spec.read_text())) and was[1] != now[1])


def changelog_changed(project: Project, spec: Path) -> bool:
    """Return whether the changelog of `spec` changed since the branch the checkout forks from: False without that
    branch, or a changelog there, like for a new package.
    """
    if not (fork := branches.fork_point(project)):
        return False
    path = spec.resolve().relative_to(project.root.resolve()).as_posix()  # the file of a link
    forked = branches.git(project, "show", f"{fork.commit}:./{path}") or ""
    if not (was := _CHANGELOG_RE.search(forked)):
        return False
    now = _CHANGELOG_RE.search(text := spec.read_text())
    return not now or forked[was.end() :].rstrip() != text[now.end() :].rstrip()  # git() strips its output


def author(project: Project) -> str:
    """Return the git user of the project, the author of its changelog entries: ``name <email>``."""
    name, email = (process.git("-C", str(project.root), "config", key) for key in ("user.name", "user.email"))
    return f"{name} <{email}>"


def add_changelog_entry(spec: str, *, evr: str, author: str, message: str, day: date) -> str:
    """Return `spec` with a changelog entry for `evr` before the others, with an empty item without `message`."""
    if "%autochangelog" in spec:
        msg = "cannot add a changelog entry: the spec uses %autochangelog"
        raise ValueError(msg)
    spec = spec if spec.endswith("\n") else f"{spec}\n"  # for a %changelog at its end
    entry = f"* {day:%a %b %d %Y} {author} - {evr}\n-{f' {message}' if message else ''}\n"
    if not (m := _CHANGELOG_RE.search(spec)):
        return f"{spec.rstrip()}\n\n%changelog\n{entry}"
    return f"{spec[: m.end()]}{entry}\n{spec[m.end() :]}"


def _check_parsed(packages: dict[str, Package], names: list[str]) -> None:
    """Raise when the specs of `names` cannot be parsed."""
    if errors := [f"{name}: {packages[name].error}" for name in names if packages[name].error]:
        msg = f"the specs cannot be parsed: {'; '.join(errors)}"
        raise RuntimeError(msg)


def _check_increased(before: dict[str, Package], after: dict[str, Package], names: list[str]) -> None:
    """Raise when the epoch-version-release of one of `names` did not increase, like with a Release in an %if not
    taken.
    """
    for name in names:
        old, new = before[name].binaries, after[name].binaries
        if old and new and evr_compare(new[0].evr, old[0].evr) <= 0:
            msg = f"{name}: its version and release did not increase, {evr(before[name])} then {evr(after[name])}"
            raise ValueError(msg)


def evr(package: Package) -> str:
    """Return the EVR of the binaries of `package`, without its dist tag, or ? when it has none."""
    return package.binaries[0].evr.removesuffix(package.dist) if package.binaries else "?"


def same_version(groups: list[list[str]], name: str) -> list[str]:
    """Return `name` and the packages of the same version, from the groups of same_version in xcraft.toml."""
    return sorted({name, *(other for group in groups if name in group for other in group)})


def check_version(packages: dict[str, Package], names: list[str], version: str) -> None:
    """Require a newer RPM version for every package being updated."""
    _check_parsed(packages, names)
    for name in names:
        if evr_compare(version, packages[name].version) <= 0:
            msg = f"{name}: --version {version} must be greater than current version {packages[name].version}"
            raise ValueError(msg)


def _download_archives(
    project: Project, before: dict[str, Package], after: dict[str, Package], names: list[str]
) -> None:
    """Download the archives of the new Source0 of `names`, and put them in their sources manifests."""
    digests: dict[str, str] = {}

    def manifest_of(name: str) -> Path:
        # the file of a link, like the sources of kernel-headers, which are the kernel's
        return (project.package_dirs[name] / "sources").resolve()

    for name in names:
        if "://" not in (url := after[name].source0):
            msg = f"the Source0 of {name} is not a URL, but {url or 'nothing'}: give the URL of its archive in its spec"
            raise ValueError(msg)
        if url not in digests:
            with project.tmp_dir("archive") as work, activity(f"downloading {url}") as on_line:
                process.download(url, work / archive_name(url), download_progress(on_line))
                digests[url] = cache_source(project.source_cache, work / archive_name(url))
        manifest = manifest_of(name)
        entries = read_manifest(manifest) if manifest.exists() else {}
        # but one its package, or another of the same manifest, has still, like as another source
        kept = {archive_name(s) for n in after if manifest_of(n) == manifest for s in after[n].sources}
        if (old := archive_name(before[name].source0)) not in kept:
            entries.pop(old, None)
        write_manifest(manifest, {**entries, archive_name(url): digests[url]})


def update_specs(
    project: Project,
    before: dict[str, Package],
    names: list[str],
    *,
    version: str,
    author: str,
    message: str,
    day: date,
) -> dict[str, Package]:
    """Bump the specs of `names`, or set their `version`, with a changelog entry of `day`, and return the packages
    after.

    The specs and the sources manifests are written back as they were on errors.
    """
    # the files of links, which stay links
    specs = {package: main_spec(project.package_dirs[package]).resolve() for package in names}
    texts = {package: spec.read_text() for package, spec in specs.items()}
    bumped = {
        package: reset_release(set_version(text, version)) if version else bump_release(text)
        for package, text in texts.items()
    }
    # and those to remove, which a new version would create
    manifests = {
        path: path.read_text() if path.exists() else None
        for name in names
        if (path := (project.package_dirs[name] / "sources").resolve())
    }
    try:
        for package, spec in specs.items():
            write_atomically(spec, bumped[package])
        # parse them again, for their new releases with their macros expanded
        after = load_packages(project)
        _check_parsed(after, names)
        _check_increased(before, after, names)
        if version:
            _download_archives(project, before, after, names)
        for package, spec in specs.items():
            write_atomically(
                spec,
                add_changelog_entry(bumped[package], evr=evr(after[package]), author=author, message=message, day=day),
            )
    except BaseException:
        for package, spec in specs.items():
            write_atomically(spec, texts[package])
        for path, text in manifests.items():
            if text is None:
                path.unlink(missing_ok=True)
            else:
                write_atomically(path, text)
        raise
    return after
