"""Release bumps, versions and changelog entries in specs, and the specs of the project bumped with them."""

from __future__ import annotations

import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast

from rpm_version import evr_compare

from xcraft import branches, process
from xcraft.display import activity, download_progress
from xcraft.packaging.sources import archive_name, cache_source, manifest_text, parse_manifest
from xcraft.packaging.specs import load_packages, main_spec
from xcraft.project import write_atomically

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import date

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
    """Return `spec` with the last number of its Release outside of macros incremented: the XCP-ng part in
    1%{?xsrel}.3%{?dist}, and not a number in a hash, like in 2.219ab5b.
    """
    m = _release(spec)
    release = m.group(1)
    outside_macros = _MACRO_RE.sub(lambda macro: "%" * len(macro.group()), release)
    if not (numbers := list(re.finditer(r"(?<![^.%])\d+(?![^.%])", outside_macros))):
        msg = f"no number to bump in Release: {release}"
        raise ValueError(msg)
    n = numbers[-1]
    return f"{spec[: m.start(1) + n.start()]}{int(n.group()) + 1}{spec[m.start(1) + n.end() :]}"


def _suffix(release: str) -> str:
    """Return the macros `release` ends with, like %{?dist}."""
    return m.group() if (m := re.search(rf"(?:{_MACRO_RE.pattern})*$", release)) else ""


def _unsuffixed(release: str) -> str:
    """Return `release` without the macros it ends with."""
    return release.removesuffix(_suffix(release))


def sub_release(spec: str, number: str = "1") -> str:
    """Return `spec` with .`number` at the end of its Release, before the macros it ends with: the first release of a
    preview, under master's, like 1.1.12.1%{?dist} under 1.1.12%{?dist}, which its next bumps increment, or the first of
    ours after an upstream one, see bumped_text().
    """
    m = _release(spec)
    if not (release := m.group(1).removesuffix(suffix := _suffix(m.group(1)))):
        msg = f"no release to add a sub-number to in Release: {m.group(1)}"
        raise ValueError(msg)
    return f"{spec[: m.start(1)]}{release}.{number}{suffix}{spec[m.end(1) :]}"


def reset_release(spec: str) -> str:
    """Return `spec` with 1 as its Release, followed by the macros its Release ends with, like ``%{?dist}``."""
    m = _release(spec)
    return f"{spec[: m.start(1)]}1{_suffix(m.group(1))}{spec[m.end(1) :]}"


def _version_span(spec: str) -> tuple[int, int]:
    """Return the span of the Version of `spec`, or of the definition of the macro its Version is, like %{usver}."""
    if not (m := _VERSION_RE.search(spec)):
        msg = "no Version in the spec"
        raise ValueError(msg)
    if not (macro := re.fullmatch(r"%\{?(\w+)\}?", m.group(1))):
        if "%" in m.group(1):
            msg = f"the Version is made of macros, {m.group(1)}, so it can't be set"
            raise ValueError(msg)
        return m.span(1)
    definition = re.compile(rf"^%(?:global|define)[ \t]+{macro.group(1)}[ \t]+(\S+)[ \t]*$", re.MULTILINE)
    if len(found := list(definition.finditer(spec))) != 1:
        msg = f"the macro of the Version, {m.group(1)}, must be defined once in the spec"
        raise ValueError(msg)
    return found[0].span(1)


def spec_version(spec: str) -> str:
    """Return the Version of `spec`, or the value of the macro its Version is, raising as set_version() does."""
    start, end = _version_span(spec)
    return spec[start:end]


def set_version(spec: str, version: str) -> str:
    """Return `spec` with `version` as its Version, or as the macro its Version is, like %{usver}."""
    start, end = _version_span(spec)
    return f"{spec[:start]}{version}{spec[end:]}"


def _path(project: Project, spec: Path) -> str:
    """Return the path of `spec` in the project, of the file of a link."""
    return spec.resolve().relative_to(project.root.resolve()).as_posix()


def bumped(project: Project, spec: Path, text: str | None = None) -> bool:
    """Return whether the branch of the checkout bumped the release of `spec` already: its latest changelog entry, or
    the one of its content `text`, is not the one of the branch it forks from, if any.
    """
    if not (fork := branches.fork_point(project)):
        return False
    forked = branches.git(project, "show", f"{fork.commit}:./{_path(project, spec)}") or ""
    return bool(
        (was := _ENTRY_RE.search(forked))
        and (now := _ENTRY_RE.search(spec.read_text() if text is None else text))
        and was[1] != now[1]
    )


def changelog_changed(project: Project, spec: Path) -> bool:
    """Return whether the changelog of `spec` changed since the branch the checkout forks from, if any."""
    if not (fork := branches.fork_point(project)):
        return False
    forked = branches.git(project, "show", f"{fork.commit}:./{_path(project, spec)}") or ""
    if not (was := _CHANGELOG_RE.search(forked)):
        return False
    now = _CHANGELOG_RE.search(text := spec.read_text())
    return not now or forked[was.end() :].rstrip() != text[now.end() :].rstrip()  # git() strips its output


def latest_entry(spec: str) -> str:
    """Return the latest changelog entry of `spec`, stripped, empty without one."""
    return cut.entries[0].strip() if (cut := _cut(spec)) and cut.entries else ""


def entry_version(spec: str) -> str | None:
    """Return the version of the latest changelog entry of `spec`, without its epoch, or None when it names none."""
    return named[0].split(":")[-1] if (cut := _cut(spec)) and (named := _first_evr(cut.entries)) else None


def author(project: Project) -> str:
    """Return the git user of the project, name <email>, the author of its changelog entries."""
    name, email = (process.git("-C", str(project.root), "config", key) for key in ("user.name", "user.email"))
    return f"{name} <{email}>"


def add_changelog_entry(spec: str, *, evr: str, author: str, message: str, day: date) -> str:
    """Return `spec` with a changelog entry for `evr` before the others, with an empty item without `message`."""
    if "%autochangelog" in spec:
        msg = "the spec uses %autochangelog, so a changelog entry can't be added"
        raise ValueError(msg)
    spec = spec if spec.endswith("\n") else f"{spec}\n"  # for a %changelog at its end
    entry = f"* {day:%a %b %d %Y} {author} - {evr}\n-{f' {message}' if message else ''}\n"
    if not (m := _CHANGELOG_RE.search(spec)):
        return f"{spec.rstrip()}\n\n%changelog\n{entry}"
    return f"{spec[: m.end()]}{entry}\n{spec[m.end() :]}"


class _Spec(NamedTuple):
    """A spec cut at its %changelog: what is before, the text before the first entry, and the entries."""

    head: str
    preamble: str
    entries: list[str]

    @property
    def release(self) -> str | None:
        return str(m.group(1)) if (m := _RELEASE_RE.search(self.head)) else None

    @property
    def version(self) -> str | None:
        return str(m.group(1)) if (m := _VERSION_RE.search(self.head)) else None


_ENTRY_START_RE = re.compile(r"^\*", re.MULTILINE)
_HEADER_RE = re.compile(
    r"\*[ \t]+(?P<date>\S+[ \t]+\S+[ \t]+\d+[ \t]+\d+)(?P<who>.*?)(?:(?P<sep>[ \t]+-[ \t]*)(?P<evr>\w\S*))?[ \t]*"
)
"""The first line of a changelog entry: its date, its author, and its epoch-version-release, if any."""
_MOST_CONFLICTS = 127
type _Merge = Callable[[str, str, str], tuple[str, bool]]
"""A merge of the texts of the official side and of the branch from a base, see merged_spec()."""


def _cut(spec: str) -> _Spec | None:
    if not (m := _CHANGELOG_RE.search(spec)) or not _RELEASE_RE.search(spec[: m.start()]):
        return None
    changelog = spec[m.end() :]
    starts = [e.start() for e in _ENTRY_START_RE.finditer(changelog)] or [len(changelog)]
    entries = [changelog[a:b] for a, b in zip(starts, [*starts[1:], len(changelog)], strict=True) if a < b]
    return _Spec(spec[: m.start()], changelog[: starts[0]], entries)


def _header(entry: str) -> str:
    return entry.split("\n", 1)[0].rstrip()


def _day(entry: str) -> date | None:
    """Return the date of the changelog `entry`, None when it has none rpm reads, whatever its day of the week."""
    if not (m := _HEADER_RE.fullmatch(_header(entry))):
        return None
    try:
        return datetime.strptime(" ".join(m["date"].split()[1:]), "%b %d %Y").date()  # noqa: DTZ007, a day
    except ValueError:
        return None


def _three_way(base: str, ours: str, theirs: str, *, labels: tuple[str, str]) -> tuple[str, bool]:
    """Return the merge of `ours` and `theirs` from `base` by git merge-file, its conflicts marked by `labels`, and
    whether it has some.
    """
    with tempfile.TemporaryDirectory(prefix="xcraft-merge-") as tmp:
        names = (labels[0], "base", labels[1])
        for name, text in zip(names, (ours, base, theirs), strict=True):
            Path(tmp, name).write_text(text)
        # with the names of the files as the labels
        merged = process.run(["git", "-C", tmp, "merge-file", "-p", "--diff3", *names], check=False, capture=True)
    if not 0 <= merged.returncode <= _MOST_CONFLICTS:  # the number of conflicts, or 255 for an error
        msg = f"git merge-file failed: {merged.stderr.strip()}"
        raise RuntimeError(msg)
    return merged.stdout, merged.returncode > 0


def _renumbered(entry: str, *, evr: str | None, day: date) -> str:
    """Return the changelog `entry` of `day`, and of `evr` when it names one."""
    if not (m := _HEADER_RE.fullmatch(header := _header(entry))):
        return entry
    named = f"{m['sep']}{evr}" if evr and m["evr"] else f"{m['sep'] or ''}{m['evr'] or ''}"
    return f"* {day:%a %b %d %Y}{m['who']}{named}{entry[len(header) :]}"


def _first_evr(entries: list[str]) -> tuple[str, str] | None:
    if not entries or not (m := _HEADER_RE.fullmatch(_header(entries[0]))) or not m["evr"] or "-" not in m["evr"]:
        return None
    version, release = str(m["evr"]).rsplit("-", 1)
    return version, release


def _next_evr(entries: list[str], *, sub: bool) -> str | None:
    if not (named := _first_evr(entries)):
        return None
    version, release = named
    try:
        return f"{version}-{_release((sub_release if sub else bump_release)(f'Release: {release}')).group(1)}"
    except ValueError:  # no number to bump
        return None


def _items(entry: str) -> str:
    return entry.split("\n", 1)[1].strip() if "\n" in entry else ""


def _new(base: _Spec, spec: _Spec) -> list[str]:
    """Return the changelog entries `spec` added since `base`: those whose header `base` does not have, so not the
    entries only changed since.
    """
    before = {_header(e) for e in base.entries}
    return [e for e in spec.entries if _header(e) not in before]


def _added(base: _Spec, official: _Spec, branch: _Spec) -> list[str]:
    """Return the changelog entries `branch` added since `base` that `official` does not have, with the same text, or
    the same items under another header, like a change of a preview landed on master by its own commits.
    """
    listed = {e.rstrip() for e in official.entries}
    landed = {_items(e) for e in _new(base, official)} - {""}
    return [e for e in _new(base, branch) if e.rstrip() not in listed and _items(e) not in landed]


def _versioned(old: _Spec, new: _Spec) -> bool:
    """Return whether `new` changed the version of `old`: its Version, or the epoch-version of its newest changelog
    entry, which tells the versions of macros, like %{upstream}.
    """
    was, now = (named[0] if (named := _first_evr(s.entries)) else None for s in (old, new))
    return new.version != old.version or (None not in (was, now) and was != now)


def _merged_entries(
    base: _Spec, official: _Spec, branch: _Spec, *, merge: _Merge, above: bool, sub: bool, day: date
) -> tuple[str, bool]:
    """Return the changelog entries of the merge of `official` and `branch` from `base`, and whether they conflict.

    The entries of `official` come with the changes `branch` made to them, merged by `merge`. The new entries of
    `branch` are inserted by date. With `above`, its newest one goes first instead, dated `day`, with the release after
    the newest of `official`, or under it with `sub`. An entry one side removed and the other changed is left marked.
    """
    before, theirs = ({_header(e): e for e in s.entries} for s in (base, branch))
    added = _added(base, official, branch)
    entries: list[str] = []
    conflicted = False
    for entry in official.entries:
        if (header := _header(entry)) not in before or before[header] == theirs.get(header):
            entries.append(entry)
        elif header in theirs or entry != before[header]:  # changed by the branch, or removed by it but changed here
            text, conflict = (
                (theirs[header], False)
                if entry == before[header]
                else merge(before[header], entry, theirs.get(header, ""))
            )
            entries.append(text)
            conflicted |= conflict
    kept = {_header(e) for e in official.entries}
    # removed by the official line but changed by the branch: marked, where the branch has them
    removed = {
        e: merge(before[h], "", e)[0] for h, e in theirs.items() if h in before and h not in kept and e != before[h]
    }
    conflicted |= bool(removed)
    if above and added:
        entries.insert(0, _renumbered(added.pop(0), evr=_next_evr(official.entries, sub=sub), day=day))
    for entry, text in [*((e, e) for e in added), *removed.items()]:
        # before the first one older, rpm requiring them by date, the newest first
        new = _day(entry)
        at = next((i for i, e in enumerate(entries) if new and (old := _day(e)) and old < new), len(entries))
        entries.insert(at, text)
    separator = "\n" if official.entries[1:] and not official.entries[0].endswith("\n\n") else "\n\n"
    ending = official.entries[-1][len(official.entries[-1].rstrip("\n")) :] if official.entries else "\n"
    return separator.join(e.rstrip("\n") for e in entries) + ending if entries else "", conflicted


def merged_spec(
    base: str, ours: str, theirs: str, *, theirs_official: bool, day: date, sub: bool = False
) -> tuple[str, bool]:
    """Return the merge of the specs `ours` and `theirs` from `base`, and whether it has conflicts left, marked with
    ours first, as the merge tools expect. One is of the official line, like master: `theirs` when `theirs_official`.

    The branch lands after the official line. When both bumped the release, the newest entry of the branch moves first,
    dated `day`. Its release is the official one bumped, or with `sub` a release under it, like a preview's under
    master's, see sub_release(). A branch that changed the version keeps its own release and entries.

    The other new entries of the branch are placed by date, and its changes to the official entries are kept. When the
    official line already has an entry of the branch, like a change of a preview landed on master, its version is kept.
    git merge-file merges the rest of the spec.
    """
    official, branch = (theirs, ours) if theirs_official else (ours, theirs)

    def merge(base: str, official: str, branch: str) -> tuple[str, bool]:
        if theirs_official:
            return _three_way(base, branch, official, labels=("branch", "official"))
        return _three_way(base, official, branch, labels=("official", "branch"))

    if branch in (official, base):
        return official, False
    if official == base:
        return branch, False
    if None in (specs := [_cut(spec) for spec in (base, official, branch)]):
        return merge(base, official, branch)
    old, line, new = cast("list[_Spec]", specs)
    # both bumped: each has new entries; not told by their Release, the same on both sides, which a conflict marked
    # in a file only, like jj's, has as its base too
    versioned = _versioned(old, new)
    own = _added(old, line, new)
    above = bool(own) and bool(_added(old, new, line)) and not versioned
    landed = not own and bool(_new(old, new))
    release = (
        _release((sub_release if sub else bump_release)(line.head)).group(1)
        if above
        else new.release
        if versioned
        else line.release
        if landed
        else None
    )

    def released(head: str) -> str:
        m = _release(head)
        return f"{head[: m.start(1)]}{release}{head[m.end(1) :]}" if release else head

    head, conflicted = merge(*(released(s.head) for s in (old, line, new)))
    preamble = line.preamble if new.preamble == old.preamble else new.preamble
    entries, conflict = _merged_entries(old, line, new, merge=merge, above=above, sub=sub, day=day)
    return f"{head}%changelog\n{preamble}{entries}", conflicted or conflict


def check_parsed(packages: dict[str, Package], names: list[str]) -> None:
    """Check that the specs of the packages `names` could be parsed, raising with the errors of rpm."""
    if errors := [f"{name}: {packages[name].error}" for name in names if packages[name].error]:
        msg = f"the specs cannot be parsed: {'; '.join(errors)}"
        raise RuntimeError(msg)


def _continuing(
    before: list[dict[str, Package]], after: list[dict[str, Package]], name: str
) -> list[tuple[str, str, str]]:
    """Return the binaries of `name` before and after, by platform, as their name and EVRs without the dist tag: matched
    by name and compatible architecture, the same or one of them noarch. A platform `name` is excluded on, before or
    after, counts for nothing: its spec has binaries there too, which are never built.
    """
    return [
        (old.name, old.evr.removesuffix(b[name].dist), new.evr.removesuffix(a[name].dist))
        for b, a in zip(before, after, strict=True)
        if not (b[name].excluded or a[name].excluded)
        for old in b[name].binaries
        for new in a[name].binaries
        if old.name == new.name and (old.arch == new.arch or "noarch" in (old.arch, new.arch))
    ]


def _check_increased(before: list[dict[str, Package]], after: list[dict[str, Package]], names: list[str]) -> None:
    """Raise when the EVR of a binary of `names` did not increase, like with a Release in an %if not taken."""
    for name in names:
        if stale := [
            f"{b}, {old} then {new}" for b, old, new in _continuing(before, after, name) if evr_compare(new, old) <= 0
        ]:
            msg = f"{name}: the version and release of its binaries did not increase: {'; '.join(stale)}"
            raise ValueError(msg)


def _advanced(before: list[dict[str, Package]], after: list[dict[str, Package]], name: str) -> bool:
    """Return whether the epoch and version of all the continuing binaries of `name` advanced, for a release reset to 1,
    rather than bumped like for a release shared with a subpackage of its own version. Raise when one went back.
    """
    pairs = [(b, old.rsplit("-", 1)[0], new.rsplit("-", 1)[0]) for b, old, new in _continuing(before, after, name)]
    if lower := [f"{b}, {old} then {new}" for b, old, new in pairs if evr_compare(new, old) < 0]:
        msg = f"{name}: the new version lowers the epoch and version of its binaries: {'; '.join(lower)}"
        raise ValueError(msg)
    return all(evr_compare(new, old) > 0 for _, old, new in pairs)


def evr(package: Package) -> str:
    """Return the EVR of the binaries of `package`, without its dist tag, or ? when it has none."""
    return package.binaries[0].evr.removesuffix(package.dist) if package.binaries else "?"


def same_version(groups: list[list[str]], name: str) -> list[str]:
    """Return `name` and the packages of the same version, from the groups of same_version in xcraft.toml."""
    return sorted({name, *(other for group in groups if name in group for other in group)})


def check_version(packages: dict[str, Package], names: list[str], version: str) -> None:
    """Require a newer RPM version for every package being updated."""
    check_parsed(packages, names)
    for name in names:
        if evr_compare(version, packages[name].version) <= 0:
            msg = f"{name}: --version {version} must be greater than current version {packages[name].version}"
            raise ValueError(msg)


def _manifests(
    project: Project, before: dict[str, Package], after: dict[str, Package], names: list[str], texts: dict[Path, str]
) -> dict[Path, str]:
    """Return the sources manifests of `names` with the archives of their new Source0, downloaded, by file, from `texts`
    or the disk.
    """
    digests: dict[str, str] = {}
    manifests: dict[Path, dict[str, str]] = {}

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
        if (manifest := manifest_of(name)) not in manifests:
            text = texts[manifest] if manifest in texts else manifest.read_text() if manifest.exists() else ""
            manifests[manifest] = parse_manifest(text)
        entries = manifests[manifest]
        # but one its package, or another of the same manifest, has still, like as another source
        kept = {archive_name(s) for n in after if manifest_of(n) == manifest for s in after[n].sources}
        if (old := archive_name(before[name].source0)) not in kept:
            entries.pop(old, None)
        entries[archive_name(url)] = digests[url]
    return {path: manifest_text(entries) for path, entries in manifests.items()}


def upstream_release(project: Project, spec: Path) -> str | None:
    """Return the Release of `spec` in the latest import of its upstream that the checkout merged, see xcraft import:
    in the latest commit changing it with an Imported-from trailer, or None without one.
    """
    path = _path(project, spec)
    log = [
        "log",
        "--no-show-signature",
        "-1",
        "--full-history",
        "--format=%H",
        "--grep=^Imported-from: ",
        *branches.heads(project),
    ]
    if not (commit := branches.git(project, *log, "--", path)):
        return None
    text = branches.git(project, "show", f"{commit}:./{path}") or ""
    return str(m[1]) if (m := _RELEASE_RE.search(text)) else None


def bumped_text(project: Project, spec: Path, text: str, *, preview: bool) -> str:
    """Return `text`, the content of `spec`, with its release bumped: its last number incremented, or else, when it is
    still the release of the latest import of its upstream, with .1 at its end, so that ours never take the next
    releases of upstream, like 3.5.1 after 3.5 rather than 3.6. On a `preview`, the first bump of a spec whose latest
    entry is master's gets a release under master's next one instead, see sub_release(): 3.5.0.1 under 3.5.1.
    """
    release = _release(text).group(1)
    upstream = upstream_release(project, spec)
    imported = upstream is not None and _unsuffixed(release) == _unsuffixed(upstream)
    if preview and branches.in_official(project, latest_entry(text), _path(project, spec)):
        return sub_release(text, "0.1" if imported else "1")
    return sub_release(text) if imported else bump_release(text)


def updated_files(
    project: Project,
    before: dict[str, Package],
    names: list[str],
    *,
    version: str,
    author: str,
    message: str,
    day: date,
    texts: dict[Path, str] | None = None,
) -> tuple[dict[Path, str], dict[str, Package]]:
    """Return the specs of `names` bumped, or set to their `version`, with a changelog entry of `day`, and their sources
    manifests with the archives of a new version, by file, and the packages after, see bumped_text(). The files of
    `texts`, by resolved path, have their text there rather than on disk, like the specs an editor changes.
    """
    texts = texts or {}
    # the files of links, which stay links
    specs = {package: main_spec(project.package_dirs[package]).resolve() for package in names}
    preview = bool(branches.preview(project))
    current = {package: texts[spec] if spec in texts else spec.read_text() for package, spec in specs.items()}
    # on all the platforms: the binaries may differ by architecture, and the package be excluded on this one
    others = [p for p in project.all_platforms() if p.platform != project.platform]
    platforms, original = [project, *others], [before, *(load_packages(p, texts) for p in others)]
    versioned = {package: set_version(current[package], version) if version else current[package] for package in specs}
    probed = (
        [load_packages(p, texts | {specs[package]: text for package, text in versioned.items()}) for p in platforms]
        if version
        else []
    )
    # the packages of the other platforms, and of the new version, parsed the first time here
    for packages in [*original[1:], *probed]:
        check_parsed(packages, names)
    bumped = {
        package: reset_release(versioned[package])
        if version and _advanced(original, probed, package)
        else bumped_text(project, spec, versioned[package], preview=preview)
        for package, spec in specs.items()
    }
    # parsed again, for their new releases with their macros expanded
    updated = [load_packages(p, texts | {spec: bumped[package] for package, spec in specs.items()}) for p in platforms]
    for packages in updated:
        check_parsed(packages, names)
    _check_increased(original, updated, names)
    after = updated[0]
    entries = {
        spec: add_changelog_entry(bumped[package], evr=evr(after[package]), author=author, message=message, day=day)
        for package, spec in specs.items()
    }
    return entries | (_manifests(project, before, after, names, texts) if version else {}), after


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
    after, see updated_files(). Nothing is written on errors.
    """
    files, after = updated_files(project, before, names, version=version, author=author, message=message, day=day)
    for path, text in files.items():
        write_atomically(path, text)
    return after
