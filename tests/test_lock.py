"""The lock of the upstream packages: its format, its validation, and how resolving records it."""

from __future__ import annotations

import difflib
import subprocess
from typing import TYPE_CHECKING

import pytest

from tests import TOML, config, xcraft
from xcraft.buildenv import resolution
from xcraft.buildenv.lock import (
    Lock,
    Locked,
    LockedError,
    LockFormatError,
    Pin,
    Recorded,
    cached_lock,
    choose_versions,
    load_lock,
    lock_path,
    save_lock,
)
from xcraft.buildenv.resolution import ResolutionError, Resolved, lock_sources, upstream_sources
from xcraft.commands import complete_upstream
from xcraft.project import Project

if TYPE_CHECKING:
    from pathlib import Path


def locked(evr: str, source: str = "foo", arch: str = "x86_64_v2") -> Locked:
    return Locked(evr=evr, arch=arch, source=source, repo="appstream", sha256="ab" * 32)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    (tmp_path / "xcraft.toml").write_text(TOML)
    monkeypatch.setenv("XCRAFT_PROJECT", str(tmp_path))
    monkeypatch.delenv("XCRAFT_ARCH", raising=False)
    return Project.find()


def should_save_the_lock_in_a_readable_format(tmp_path: Path) -> None:
    project = Project(tmp_path, config())
    pin = Pin(evr="2.39-145.el10_2", arch="aarch64", sha256="ab" * 32, source="glibc")
    lock = Lock(
        sources={"glibc": "2.39-145.el10_2", "openssl": "1:3.5.8-1.el10_2", "pixman": "0.43.4-2.el10"},
        binaries={
            "aarch64": {"glibc": pin, "pixman": pin.model_copy(update={"evr": "0.43.4-2.el10", "source": "pixman"})}
        },
        runtime={"aarch64": ["glibc"]},
        iso={"aarch64": ["pixman"]},
        image={"aarch64": ["glibc"]},
        roots=Recorded(shared={"qemu": ["pixman"]}, arches={"aarch64": {"qemu": ["glibc", "pixman"]}}),
    )
    save_lock(project, lock)
    assert lock_path(project) == tmp_path / "xcraft.lock"
    assert load_lock(project) == lock
    text = lock_path(project).read_text()
    # one line per package, for readable diffs, and the differences of an architecture in its own table
    assert '[sources]\n"glibc" = "2.39-145.el10_2"\n' in text
    assert '[roots.aarch64]\n"qemu" = [\n    "glibc",\n    "pixman",\n]\n' in text
    assert '[roots]  # the upstream binary packages of the build roots, but the root\'s\n"qemu" = [\n' in text
    # the binary packages, pinned by architecture, in a format of its own
    assert text.startswith(
        "# written by xcraft: the versions of the upstream packages, for all the architectures\n\nversion = 4\n"
    )
    assert f'"glibc" = "2.39-145.el10_2 aarch64 {"ab" * 32} glibc"\n' in text


def should_parse_the_lock_again_only_when_changed(tmp_path: Path) -> None:
    project = Project(tmp_path, config())
    save_lock(project, Lock(sources={"glibc": "1-1"}))
    parsed = cached_lock(project)
    assert cached_lock(project) is parsed  # shared by the callers only reading it
    # but a copy for each caller, which may change it
    first = load_lock(project)
    first.sources["zlib"] = "1-1"
    assert cached_lock(project) is parsed
    assert load_lock(project).sources == {"glibc": "1-1"}
    save_lock(project, first)
    assert cached_lock(project) is not parsed
    assert load_lock(project).sources == {"glibc": "1-1", "zlib": "1-1"}


def should_reject_invalid_locks(tmp_path: Path) -> None:
    project = Project(tmp_path, config())
    # pins of one format, in full
    with pytest.raises(ValueError, match="not a pinned binary package: 1-1 aarch64"):
        Pin.model_validate("1-1 aarch64")
    with pytest.raises(ValueError, match="sha256"):
        Pin.model_validate(f"1-1 aarch64 {'ab' * 31} glibc")
    pin = Pin(evr="1-1", arch="aarch64", sha256="ab" * 32, source="glibc")
    # the packages of the images, of the build roots, of the published repositories and of the tools making the ISO,
    # all pinned, of locked sources
    for invalid, problem in (
        ({"image": {"aarch64": ["glibc"]}}, "these architectures have no pinned binary packages: aarch64"),
        ({"binaries": {"aarch64": {"glibc": pin}}, "roots": Recorded(shared={"qemu": ["bash"]})}, "aren't pinned"),
        ({"binaries": {"aarch64": {"glibc": pin}}, "sources": {}}, "of source packages that aren't locked: glibc"),
    ):
        with pytest.raises(ValueError, match=problem):
            Lock.model_validate({"sources": {"glibc": "1-1"}, **invalid})
    # none written
    invalid = Lock(sources={"glibc": "1-1"}, binaries={"aarch64": {"glibc": pin}})
    invalid.image["aarch64"] = ["bash"]
    with pytest.raises(ValueError, match="these binary packages of aarch64 aren't pinned in the lock: bash"):
        save_lock(project, invalid)
    assert not lock_path(project).exists()
    # a lock of another xcraft
    lock_path(project).write_text('version = 5\n\n[sources]\n"glibc" = "1-1"\n')
    with pytest.raises(
        LockFormatError, match="the lock has the unsupported format 5, so it can't be read: the current format is 4"
    ):
        load_lock(project)
    # nor one that isn't TOML, named
    lock_path(project).write_text('[sources\n"glibc" = "1-1"\n')
    with pytest.raises(ValueError, match=r"^xcraft.lock isn't valid TOML, so it can't be read: .*\(at line 1"):
        load_lock(project)


def _jj_conflict(base: str, ours: str, theirs: str) -> str:
    """Return the conflict of the whole of `ours` and `theirs`, as jj marks it by default: a diff from the base."""
    diff = (
        f"{line[0]}{line[2:]}" for line in difflib.ndiff(base.splitlines(keepends=True), ours.splitlines(keepends=True))
    )
    return (
        f"<<<<<<< conflict 1 of 1\n%%%%%%% diff from: base\n\\\\\\\\\\\\\\        to: side #1\n"
        f"{''.join(line for line in diff if not line.startswith('?'))}"
        f"+++++++ side #2\n{theirs}>>>>>>> conflict 1 of 1 ends\n"
    )


@pytest.mark.parametrize("style", ["merge", "diff3", "jj"])
def should_merge_the_sides_of_the_merge_conflicts_of_the_lock(project: Project, tmp_path: Path, style: str) -> None:
    def pin(evr: str, source: str) -> Pin:
        return Pin(evr=evr, arch="x86_64_v2", sha256="ab" * 32, source=source)

    base = Lock(
        sources={"bash": "5.2-1", "glibc": "2.39-1"},
        binaries={"x86_64_v2": {"bash": pin("5.2-1", "bash"), "glibc": pin("2.39-1", "glibc")}},
        image={"x86_64_v2": ["bash"]},
        roots=Recorded(shared={"qemu": ["bash", "glibc"]}),
    )
    # glibc updated on both sides, the newer on theirs, and the build root of qemu changed on both
    ours, theirs = base.model_copy(deep=True), base.model_copy(deep=True)
    ours.sources |= {"glibc": "2.39-10", "acl": "2.4-1"}
    ours.binaries["x86_64_v2"] |= {"glibc": pin("2.39-10", "glibc"), "acl": pin("2.4-1", "acl")}
    ours.roots.shared["qemu"] = ["acl", "bash", "glibc"]
    theirs.sources |= {"glibc": "2.39-9.el10_1", "attr": "2.5-1"}
    theirs.binaries["x86_64_v2"] |= {"glibc": pin("2.39-9.el10_1", "glibc"), "attr": pin("2.5-1", "attr")}
    theirs.roots.shared["qemu"] = ["attr", "bash", "glibc"]
    texts = []
    for lock in (ours, base, theirs):
        save_lock(project, lock)
        texts.append(lock_path(project).read_text())
    if style == "jj":
        conflict = _jj_conflict(texts[1], texts[0], texts[2])
    else:
        for name, text in zip(("ours", "base", "theirs"), texts, strict=True):
            (tmp_path / name).write_text(text)
        merge = ["git", "merge-file", "-p", *(["--diff3"] if style == "diff3" else []), "ours", "base", "theirs"]
        conflict = subprocess.run(merge, cwd=tmp_path, capture_output=True, text=True, check=False).stdout
    lock_path(project).write_text(conflict)
    assert "<<<<<<<" in conflict
    # read: the newer versions and their pins, both sides' new packages, and the build root of qemu to resolve again
    merged = load_lock(project)
    assert merged.sources == {"acl": "2.4-1", "attr": "2.5-1", "bash": "5.2-1", "glibc": "2.39-10"}
    assert merged.binaries["x86_64_v2"]["glibc"] == pin("2.39-10", "glibc")
    assert merged.binaries["x86_64_v2"].keys() == {"acl", "attr", "bash", "glibc"}
    assert merged.image == base.image
    assert merged.roots == Recorded()
    # refused as it is by --locked
    project.frozen = True
    with pytest.raises(LockedError, match=r"xcraft\.lock has merge conflicts, so --locked refuses it"):
        load_lock(project)
    # written without them by xcraft resolve, telling the versions chosen
    code, output = xcraft("resolve")
    assert code == 0, output
    assert "the sides of the merge locked glibc in 2.39-9.el10_1 and 2.39-10, so the newer one is kept" in output
    assert "resolved the merge conflicts of xcraft.lock" in output
    assert "<<<<<<<" not in lock_path(project).read_text()
    assert load_lock(Project.find()) == merged


def should_upgrade_locks_of_earlier_formats(tmp_path: Path) -> None:
    project = Project(tmp_path, config())
    # without the tables sign, unsigned, lint or root: read, and written in the current one
    lock_path(project).write_text('version = 1\n\n[sources]\n"glibc" = "1-1"\n')
    save_lock(project, load_lock(project))
    assert lock_path(project).read_text().splitlines()[2] == "version = 4"


def should_share_entries_found_on_the_first_architecture() -> None:
    recorded = Recorded()

    def record(arch: str, name: str, values: list[str]) -> None:
        recorded.record(arch, "x86_64_v2", name, values)

    # what another architecture finds is its own, while the first one has not found it
    record("aarch64", "qemu", ["pixman", "libpng"])
    assert (recorded.shared, recorded.arches) == ({}, {"aarch64": {"qemu": ["libpng", "pixman"]}})
    # what the first one finds is shared, and the same elsewhere is not their own anymore
    record("x86_64_v2", "qemu", ["pixman", "libpng"])
    assert (recorded.shared, recorded.arches) == ({"qemu": ["libpng", "pixman"]}, {})
    record("x86_64_v2", "qemu", ["pixman", "libpng", "libaio"])
    assert recorded.of("aarch64") == {"qemu": ["libaio", "libpng", "pixman"]}
    # then the other architectures have their own entries, which replace the shared ones, with less too
    record("aarch64", "qemu", ["pixman"])
    record("aarch64", "xen", ["lzo"])
    record("aarch64", "vmss", [])
    assert recorded.arches == {"aarch64": {"qemu": ["pixman"], "xen": ["lzo"]}}
    assert recorded.of("x86_64_v2") == {"qemu": ["libaio", "libpng", "pixman"]}
    # finding the shared entry again removes their own
    record("aarch64", "qemu", ["libaio", "libpng", "pixman"])
    record("aarch64", "xen", [])
    assert recorded.arches == {}
    # the first one finding nothing, and another one something, in any order: the first one does not get it
    for order in ([("x86_64_v2", []), ("aarch64", ["lzo"])], [("aarch64", ["lzo"]), ("x86_64_v2", [])]):
        recorded = Recorded()
        for arch, values in order:
            record(arch, "xen", values)
        assert (recorded.of("x86_64_v2"), recorded.of("aarch64")) == ({}, {"xen": ["lzo"]})


def should_refuse_lock_changes_when_locked(tmp_path: Path) -> None:
    project = Project(tmp_path, config())
    lock = Lock(sources={"bash": "5.2-3"})
    save_lock(project, lock)
    project.frozen = True
    save_lock(project, lock)  # unchanged
    lock.sources["zlib-ng"] = "2.2-1"
    with pytest.raises(RuntimeError, match=r"--locked forbids it: \+sources zlib-ng-2\.2-1$"):
        save_lock(project, lock)
    assert "zlib-ng" not in load_lock(project).sources


def should_choose_versions_that_all_the_architectures_have() -> None:
    x86 = {"glibc": ["2.39-142", "2.39-145", "2.39-146"], "macros": ["1-21.el10", "1-22.el10"], "lcov": ["2.0-5"]}
    arm = {"glibc": ["2.39-142", "2.39-145"], "macros": ["1-21.el10", "1-22.el10", "1-23.el10"]}
    # the latest version all the architectures having them have
    assert choose_versions({"x86_64_v2": x86, "aarch64": arm}) == {
        "glibc": "2.39-145",
        "lcov": "2.0-5",
        "macros": "1-22.el10",
    }
    # without a version all of them have, the latest one of the first
    assert choose_versions({"x86_64_v2": {"glibc": ["2.39-146"]}, "aarch64": arm}) == {
        "glibc": "2.39-146",
        "macros": "1-23.el10",
    }


def should_keep_sources_locked_meanwhile_by_another_command(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    def versions(platform: Project, _sources: list[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        if platform == project:  # by another command, meanwhile, once: the architectures are looked for together
            save_lock(project, Lock(sources={"foo": "2-1"}))
        return {"foo": ["1-1"], "bar": ["3-1"]}, {}

    monkeypatch.setattr("xcraft.buildenv.resolution.available_versions", versions)
    lock_sources(project, ["foo", "bar"])
    assert load_lock(project).sources == {"foo": "2-1", "bar": "3-1"}


def should_hold_back_versions_whose_source_packages_are_not_published(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = {"foo": ["1-1", "2-1"], "bar": ["3-1"], "toy": ["4-1"]}
    repos = {"foo": ["baseos"], "bar": ["appstream"], "toy": ["toys"]}  # toys has no source repository
    monkeypatch.setattr("xcraft.buildenv.resolution.available_versions", lambda _platform, _sources: (found, repos))
    monkeypatch.setattr(
        "xcraft.buildenv.resolution.published_sources", lambda _project, _repos: {"foo": {"1-1"}, "bar": set()}
    )
    # the latest versions published, and those held back
    assert resolution.latest_versions(project, ["foo", "bar", "toy"]) == (
        {"foo": "1-1", "toy": "4-1"},
        {"foo": "2-1", "bar": "3-1"},
    )
    with pytest.raises(
        ResolutionError, match=r"no version of the source RPM of these upstream packages is published: bar 3-1$"
    ):
        lock_sources(project, ["foo", "bar"])


def should_keep_pins_locked_meanwhile_by_another_command(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    # foo's pin, of a source the lock read first does not have
    packages = {"glibc": locked("2.39-1", "glibc"), "foo": locked("2-1", "foo")}
    resolved = Resolved(packages=packages, image=["foo", "glibc"])
    resolutions = []

    def image(_platform: Project) -> Resolved:
        if not resolutions:
            save_lock(project, Lock(sources={"foo": "2-1", "glibc": "2.39-1"}))  # by another command, meanwhile
        resolutions.append(_platform.arch)
        return resolved

    monkeypatch.setattr("xcraft.buildenv.resolution._image", image)
    monkeypatch.setattr("xcraft.buildenv.resolution._roots", lambda _: resolved)
    resolution._record(project)
    lock = load_lock(project)
    assert lock.sources == {"foo": "2-1", "glibc": "2.39-1"}
    assert lock.image == {platform.arch: ["foo", "glibc"] for platform in project.all_platforms()}


def should_keep_pins_until_pinned_again_on_purpose(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    published = {"sha256": "ab" * 32, "evr": "2.39-1"}

    def image(_platform: Project) -> Resolved:
        glibc = Locked(
            evr=published["evr"], arch="x86_64_v2", source="glibc", repo="baseos", sha256=published["sha256"]
        )
        return Resolved(packages={"glibc": glibc}, image=["glibc"])

    monkeypatch.setattr("xcraft.buildenv.resolution._image", image)
    monkeypatch.setattr("xcraft.buildenv.resolution._roots", image)
    save_lock(project, Lock(sources={"glibc": "2.39-1"}))

    def pinned() -> set[str]:
        return {pins["glibc"].sha256 for pins in load_lock(project).binaries.values()}

    resolution._record(project)
    assert pinned() == {"ab" * 32}
    # published again, with other contents: the pin is kept, until pinned again on purpose
    published["sha256"] = "cd" * 32
    resolution._record(project)
    assert pinned() == {"ab" * 32}
    resolution._record(project, frozenset({"glibc"}))
    assert pinned() == {"cd" * 32}
    # another binary package of the same source version, like a rebuild: not pinned without an update either
    published["evr"] = "2.39-1.1"
    with pytest.raises(ResolutionError, match=r"glibc is pinned for .* as 2\.39-1 .*, but resolved as 2\.39-1\.1"):
        resolution._record(project)
    resolution._record(project, frozenset({"glibc"}))
    assert {pins["glibc"].evr for pins in load_lock(project).binaries.values()} == {"2.39-1.1"}
    # one name of two packages
    other = Locked(evr="2.39-2", arch="x86_64_v2", source="glibc", repo="baseos", sha256="ef" * 32)
    monkeypatch.setattr(
        "xcraft.buildenv.resolution._roots", lambda p: image(p).model_copy(update={"packages": {"glibc": other}})
    )
    with pytest.raises(
        ResolutionError, match=r"glibc is resolved for .* as 2\.39-1\.1 .* by one resolution, and as 2\.39-2"
    ):
        resolution._record(project)


def should_keep_the_build_roots_that_cannot_be_resolved(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    (project.root / "base/foo").mkdir(parents=True)
    (project.root / "base/foo/foo.spec").write_text("foo")
    image = Resolved(packages={"glibc": locked("2.39-1", "glibc"), "zlib": locked("1-1", "zlib")}, image=["glibc"])
    save_lock(project, Lock(sources={"glibc": "2.39-1", "zlib": "1-1"}, roots=Recorded(shared={"foo": ["zlib"]})))
    monkeypatch.setattr("xcraft.buildenv.resolution._image", lambda _: image)
    # a build root not resolved keeps what the lock has for it
    monkeypatch.setattr(
        "xcraft.buildenv.resolution._roots", lambda _: image.model_copy(update={"errors": {"foo": "no zlib"}})
    )
    resolution._record(project)
    assert load_lock(project).roots.shared == {"foo": ["zlib"]}
    # an image not resolved is not recorded
    monkeypatch.setattr(
        "xcraft.buildenv.resolution._image", lambda _: image.model_copy(update={"errors": {"image": "no glibc"}})
    )
    with pytest.raises(ResolutionError, match="cannot be resolved for x86_64_v2: no glibc"):
        resolution._record(project)


def should_name_upstream_packages_by_those_pinned(project: Project) -> None:
    # without the repositories, which may not have the binary package any more
    pin = Pin(evr="2-1", arch="noarch", sha256="ab" * 32, source="toyrun")
    binaries = {"aarch64": {"toyrun-bin": pin}, "x86_64_v2": {"zlib": pin.model_copy(update={"source": "zlib-ng"})}}
    save_lock(project, Lock(sources={"toyrun": "2-1", "zlib-ng": "2-1", "zlib": "1-1"}, binaries=binaries))
    # a source package rather than a binary one of its name
    assert upstream_sources(project, ["toyrun-bin", "zlib"]) == ["toyrun", "zlib"]


def should_complete_the_names_of_upstream_packages(project: Project) -> None:
    assert complete_upstream("") == []  # no lock yet
    pin = Pin(evr="1:29.4-14.el10_2.4", arch="noarch", sha256="ab" * 32, source="emacs")
    lock = Lock(
        sources={"ca-certificates": "2025.2.80_v9.0.305-102.el10_1", "emacs": "29.4-14.el10_2.4"},
        binaries={"aarch64": {"emacs-filesystem": pin}, "x86_64_v2": {"emacs-filesystem": pin, "emacs-nox": pin}},
    )
    save_lock(project, lock)
    # source and binary names, once each
    assert complete_upstream("emacs") == ["emacs", "emacs-filesystem", "emacs-nox"]
    assert complete_upstream("ca-ce") == ["ca-certificates"]
    assert complete_upstream("nothing") == []
