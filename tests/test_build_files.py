"""The builds without containers: their trees and sources, their orchestration, the checks and recordings of what
they made, the local repositories, the queue, the estimates, and cleaning.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from pathlib import Path

import pytest

from tests import TOML, cache_build, config, ours
from xcraft.buildenv import localrepo, resolution
from xcraft.buildenv.buildlock import load_builds, save_builds
from xcraft.buildenv.graph import GraphError
from xcraft.buildenv.localrepo import OUTPUT_MARKER, RepoError, extra_rpms, fresh_dir
from xcraft.buildenv.lock import Lock, Pin, save_lock
from xcraft.buildenv.resolution import Resolved
from xcraft.builds import ccache, lint, rpmbuild, scheduler
from xcraft.builds.cache import BuildError, cache_keys, previous_duration
from xcraft.builds.checks import check_made, record_rpm_deps
from xcraft.builds.clean import Retention, freed, remove, repos_disk_usage, routine_removal, sources_removal
from xcraft.builds.progress import queued
from xcraft.builds.rpmbuild import prepare_tree
from xcraft.distribution.publish import build_dependencies
from xcraft.packages import Binary, Package
from xcraft.packaging import specs
from xcraft.packaging.sources import SourceError, cache_source, fetch_sources, parse_manifest, write_manifest
from xcraft.packaging.specs import STAGED_TIME, hash_dir, main_spec
from xcraft.project import Extra, Project
from xcraft.signing import Signer


@pytest.fixture
def signer(build_signer: tuple[str, Path]) -> Signer:
    return Signer(*build_signer)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    (tmp_path / "xcraft.toml").write_text(TOML)
    return Project(tmp_path, config())


def files(path: Path) -> list[str]:
    return sorted(p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file())


def should_stage_the_build_tree_like_a_packaging_repository(project: Project, tmp_path: Path) -> None:
    pkg = project.root / "base/foo"
    (pkg / "sub").mkdir(parents=True)
    for name in ("foo.spec", "foo-helper.spec", "fix.patch", "sub/conf", "origin"):
        (pkg / name).write_text(name)
    (tmp_path / "foo-1.0.tar.gz").write_text("archive")
    write_manifest(pkg / "sources", {"foo-1.0.tar.gz": cache_source(project.source_cache, tmp_path / "foo-1.0.tar.gz")})

    (pkg / "fix.patch").chmod(0o700)
    (pkg / "empty").mkdir()
    previous = os.umask(0o077)  # whatever the umask
    try:
        tree = prepare_tree(project, "foo", hash_dir(pkg, project.root))
    finally:
        os.umask(previous)
    # other specs are sources of the main one
    assert files(tree) == ["SOURCES/fix.patch", "SOURCES/foo-1.0.tar.gz", "SOURCES/foo-helper.spec", "SOURCES/sub/conf",
                           "SPECS/foo.spec"]  # fmt: skip
    assert (tree / "SOURCES/foo-1.0.tar.gz").samefile(next(project.source_cache.glob("*/foo-1.0.tar.gz")))
    # what the hash covers only: the same tree for the same hash, whatever the checkout
    assert not (tree / "SOURCES/empty").exists()
    modes = {path.relative_to(tree).as_posix(): path.stat().st_mode & 0o777 for path in tree.rglob("*")}
    assert modes == {"SOURCES": 0o755, "SOURCES/fix.patch": 0o755, "SOURCES/foo-1.0.tar.gz": 0o444,
                     "SOURCES/foo-helper.spec": 0o644, "SOURCES/sub": 0o755, "SOURCES/sub/conf": 0o644,
                     "SPECS": 0o755, "SPECS/foo.spec": 0o644}  # fmt: skip
    assert {path.stat().st_mtime for path in [tree, *tree.rglob("*")]} == {STAGED_TIME}
    # nor another one than the one of the key
    with pytest.raises(BuildError, match="base/foo changed since the builds started"):
        prepare_tree(project, "foo", "0" * 64)

    write_manifest(pkg / "sources", {"foo-2.0.tar.gz": "0" * 64})
    project.parsed = {"foo": Package(name="foo", source0="foo-2.0.tar.gz")}  # not a URL to download it from
    with pytest.raises(
        BuildError,
        match=re.escape("foo-2.0.tar.gz is not in the source cache, the remote storage, nor at a URL of the spec"),
    ):
        prepare_tree(project, "foo")


@pytest.mark.parametrize("name", ["{outside}", "../../../outside", "sub/../x", ".."])
def should_refuse_manifest_archives_outside_the_cache(name: str, project: Project, tmp_path: Path) -> None:
    """A manifest naming a file out of the cache, of the right SHA-256, leaves it as it is."""
    pkg = project.root / "base/foo"
    pkg.mkdir(parents=True)
    (pkg / "foo.spec").write_text("foo")
    (outside := tmp_path / "outside").write_text("known")
    (pkg / "sources").write_text(f"{hashlib.sha256(b'known').hexdigest()}  {name.format(outside=outside)}\n")
    with pytest.raises(SourceError, match="invalid sources manifest"):
        prepare_tree(project, "foo")
    assert outside.read_text() == "known"
    assert outside.stat().st_mode & 0o777 != 0o444


def should_parse_the_lines_of_a_sources_manifest() -> None:
    digest = "a" * 64
    assert parse_manifest(f"{digest}  foo.tar.gz\n\n  \n{digest}\tfoo bar.tgz \n") == {
        "foo.tar.gz": digest,
        "foo bar.tgz": digest,
    }
    for text in (f"{digest.upper()}  foo", f"{digest}", "abc  foo", f"{digest}  foo\n{digest}  foo"):
        with pytest.raises(SourceError):
            parse_manifest(text)
    # the name of the pages of the directories of the storage
    with pytest.raises(SourceError, match=re.escape("reserved file name: 'index.html'")):
        parse_manifest(f"{digest}  index.html")


def should_refuse_to_link_a_file_to_itself(tmp_path: Path) -> None:
    (file := tmp_path / "file").write_text("kept")
    with pytest.raises(RepoError, match="to itself"):
        localrepo.link(file, tmp_path / "." / "file")
    assert file.read_text() == "kept"


def should_stage_the_archives_of_the_manifest_as_hashed(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = project.root / "base/foo"
    pkg.mkdir(parents=True)
    (pkg / "foo.spec").write_text("foo")
    digests = {}
    for version in ("1", "2"):
        (archive := tmp_path / f"foo-{version}.tar.gz").write_text(version)
        digests[archive.name] = cache_source(project.source_cache, archive)
    write_manifest(pkg / "sources", {"foo-1.tar.gz": digests["foo-1.tar.gz"]})
    hashed = hash_dir(pkg, project.root)
    fetch = rpmbuild.fetch_sources

    # the manifest edited once hashed, and restored after
    def edited(project: Project, name: str, manifest: dict[str, str] | None = None) -> list[str]:
        write_manifest(pkg / "sources", {"foo-2.tar.gz": digests["foo-2.tar.gz"]})
        return fetch(project, name, manifest)

    monkeypatch.setattr(rpmbuild, "fetch_sources", edited)
    tree = prepare_tree(project, "foo", hashed)
    write_manifest(pkg / "sources", {"foo-1.tar.gz": digests["foo-1.tar.gz"]})
    assert hash_dir(pkg, project.root) == hashed
    # the archive of the manifest hashed, not of the one read after
    assert sorted(p.name for p in (tree / "SOURCES").iterdir()) == ["foo-1.tar.gz"]


def should_download_a_source_archive_from_any_url_of_its_name(project: Project, tmp_path: Path) -> None:
    # the first of the URLs of the spec giving its name serves none, and the second another
    (tmp_path / "other").mkdir()
    (tmp_path / "other/foo-1.tar.gz").write_text("other")
    (tmp_path / "served").mkdir()
    (served := tmp_path / "served/foo-1.tar.gz").write_text("foo")
    # and before the one serving it, those rpm takes, but not urllib: not tried
    urls = [
        (tmp_path / "missing/foo-1.tar.gz").as_uri(),
        (tmp_path / "other/foo-1.tar.gz").as_uri(),
        "http://[invalid/foo-1.tar.gz",
        "http://[invalid/download#/foo-1.tar.gz",
        served.as_uri(),
    ]
    project.parsed = {"foo": Package(name="foo", sources=urls)}
    digest = hashlib.sha256(b"foo").hexdigest()
    assert fetch_sources(project, "foo", {"foo-1.tar.gz": digest}) == []
    assert (project.source_cache / digest / "foo-1.tar.gz").read_text() == "foo"


def should_download_extra_upstream_packages_as_pinned(project: Project, tmp_path: Path) -> None:
    (served := tmp_path / "foo-1.0-1.noarch.rpm").write_bytes(b"pinned")
    pinned = hashlib.sha256(b"pinned").hexdigest()
    project.config.extra_upstream = {"foo": Extra(url=served.as_uri(), sha256=pinned)}
    [rpm] = extra_rpms(project)
    assert rpm.read_bytes() == b"pinned"
    # damaged in the cache: downloaded again
    rpm.write_bytes(b"damaged")
    assert extra_rpms(project)[0].read_bytes() == b"pinned"
    # of other contents at its URL: refused
    served.write_bytes(b"other")
    rpm.unlink()
    with pytest.raises(RepoError, match=f"has other contents, {hashlib.sha256(b'other').hexdigest()}, than pinned"):
        extra_rpms(project)


def should_replace_a_package_linked_in_a_repository(tmp_path: Path) -> None:
    # the builds of two keys, with packages of the same name, in a repository
    first, second, repo = tmp_path / "first.rpm", tmp_path / "second.rpm", tmp_path / "repo.rpm"
    first.write_text("first")
    second.write_text("second")
    localrepo.link(first, repo)
    localrepo.link(second, repo)
    assert repo.read_text() == "second"
    assert first.read_text() == "first"  # in the cache, as built
    localrepo.link(second, repo)  # again
    assert repo.samefile(second)


def should_find_the_main_spec_of_a_package(tmp_path: Path) -> None:
    (tmp_path / "grub").mkdir()
    (tmp_path / "grub/grub2.spec").write_text("")
    assert main_spec(tmp_path / "grub").name == "grub2.spec"
    (tmp_path / "grub/other.spec").write_text("")
    with pytest.raises(RuntimeError, match=re.escape("Missing spec file: grub/grub.spec. Multiple other specs found.")):
        main_spec(tmp_path / "grub")


def removed(project: Project, removal: dict[str, list[Path]]) -> int:
    """Remove what `removal` has, as xcraft clean does, and return how many bytes that freed."""
    size = freed([p for paths in removal.values() for p in paths])
    remove(project, removal)
    return size


def should_keep_the_isos_of_the_checkout_when_cleaning(project: Project) -> None:
    isos, cache = project.state / "iso", project.state / "cache/isos" / project.arch
    isos.mkdir(parents=True)
    for key in ("current", "old"):
        (cache / key).mkdir(parents=True)
        (cache / key / "image.iso").write_bytes(key.encode() * 4096)
        (isos / f"{key}-{project.arch}.iso").hardlink_to(cache / key / "image.iso")
    # copied, by an xcraft of before, or elsewhere
    (isos / f"copied-{project.arch}-netinstall-partial.iso").write_bytes(b"current" * 4096)
    # those of the other architectures, and of other names
    others = [f"current-{project.arch}_other-netinstall.iso", f"current-other-{project.arch}_other.iso", "mine.iso"]
    for name in others:
        (isos / name).write_bytes(b"other")
    removal = routine_removal(project, [{}], isos={"current"})
    assert set(removal) == {"outdated ISOs", "ISOs in .xcraft/iso"}
    assert removed(project, removal) > 0
    assert sorted(p.name for p in cache.iterdir()) == ["current"]
    assert sorted(p.name for p in isos.iterdir()) == sorted([f"current-{project.arch}.iso", *others])
    # all of them with the current ones, like xcraft clean --reset
    assert removed(project, routine_removal(project, [{}], isos={"current"}, current=True)) > 0
    assert not cache.exists() or not any(cache.iterdir())
    assert sorted(p.name for p in isos.iterdir()) == sorted(others)


def written(state: Path, paths: list[str]) -> None:
    """Write the files `paths` of 8 KiB in `state`."""
    for path in paths:
        (state / path).parent.mkdir(parents=True, exist_ok=True)
        (state / path).write_bytes(b"x" * 8192)


def should_clean_only_the_given_packages(project: Project) -> None:
    written(project.state, ["cache/builds/one/x86_64_v2/foo/old/RPMS/foo.rpm", "build/foo/SPECS/foo.spec",
                            "ccache/foo/data", "cache/builds/one/x86_64_v2/bar/current/RPMS/bar.rpm",
                            "cache/builds/one/x86_64_v2/bar/old/RPMS/bar.rpm", "build/bar/SPECS/bar.spec",
                            "ccache/bar/data"])  # fmt: skip
    keys = {"foo": "current", "bar": "current"}
    remove(project, routine_removal(project, [keys], ["bar"], isos=set()))
    assert files(project.state) == ["build/foo/SPECS/foo.spec", "cache/builds/one/x86_64_v2/bar/current/RPMS/bar.rpm",
                                    "cache/builds/one/x86_64_v2/foo/old/RPMS/foo.rpm", "ccache/foo/data"]  # fmt: skip


def should_free_only_what_no_repository_links_when_cleaning(project: Project) -> None:
    written(project.state, ["cache/builds/one/x86_64_v2/bar/current/RPMS/bar.rpm"])
    rpm = project.state / "cache/builds/one/x86_64_v2/bar/current/RPMS/bar.rpm"
    # what the local repository, the snapshot and the repositories of xcraft repo still link
    for linked in (project.state / "repo/bar.rpm", project.state / "publish/base/x86_64_v2/bar.rpm",
                   project.root / "repo/bar.rpm"):  # fmt: skip
        linked.parent.mkdir(parents=True, exist_ok=True)
        linked.hardlink_to(rpm)
    assert removed(project, routine_removal(project, [{"bar": "current"}], ["bar"], isos=set(), current=True)) == 0
    # the local repository and the snapshot stay, as they have the builds of the other packages too
    assert [f for f in files(project.state) if "bar" in f] == ["publish/base/x86_64_v2/bar.rpm", "repo/bar.rpm"]
    assert removed(project, routine_removal(project, [{"bar": "current"}], isos=set(), current=True)) == 0
    assert not [f for f in files(project.state) if "bar" in f]
    # still in repo/, counted as its disk usage once xcraft repo made it
    assert repos_disk_usage(project) == 0
    (project.root / "repo" / OUTPUT_MARKER).touch()
    assert repos_disk_usage(project) == 8192


def should_keep_sources_and_current_builds_when_cleaning(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    state = project.state
    written(state, ["cache/sources/abc/foo.tar.gz", "cache/builds/one/x86_64_v2/foo/current/RPMS/foo.rpm",
                    "cache/builds/one/x86_64_v2/foo/old/RPMS/foo.rpm",
                    "cache/builds/one/x86_64_v2/gone/old/RPMS/gone.rpm",
                    "build/foo/SPECS/foo.spec", "repo/foo.rpm", "ccache/foo/data",
                    # the caches of what this process read, and of the rest
                    "cache/specs/x86_64_v2/current.json", "cache/specs/x86_64_v2/old.json",
                    "cache/resolved/x86_64_v2/current.json", "cache/resolved/x86_64_v2/old.json",
                    # of another architecture: see xcraft clean --arch
                    "cache/specs/aarch64/old.json", "cache/resolved/aarch64/old.json",
                    "cache/checks/installable/old", "cache/upstream/old.json", "cache/rpms/old.rpm",
                    "cache/rpmdb/old/rpmdb.sqlite", "reproduce/foo/again/RPMS/foo.rpm",
                    "cache/srpms/old.src.rpm", "cache/builds/key/x86_64_v2/foo/old/RPMS/foo.rpm",
                    "cache/builds/key/x86_64_v2/foo/current/RPMS/foo.rpm",
                    "cache/builds/key/aarch64/foo/old/RPMS/foo.rpm",
                    "logs/foo.log", "logs/gone.log", "logs/_resolve.log"])  # fmt: skip
    (project.root / "base/foo").mkdir(parents=True)  # but not gone, removed from the project
    monkeypatch.setattr(specs, "_read", {state / "cache/specs/x86_64_v2/current.json"})
    monkeypatch.setattr(resolution, "_resolved", {state / "cache/resolved/x86_64_v2/current.json": Resolved()})
    keys = {"foo": "current"}
    remove(project, routine_removal(project, [keys], isos=set()))
    kept = [
        "cache/builds/key/aarch64/foo/old/RPMS/foo.rpm",
        "cache/resolved/aarch64/old.json",
        "cache/sources/abc/foo.tar.gz",
        "cache/specs/aarch64/old.json",
        "logs/_resolve.log",
        "logs/foo.log",
    ]
    current = [
        "cache/builds/key/x86_64_v2/foo/current/RPMS/foo.rpm",
        "cache/builds/one/x86_64_v2/foo/current/RPMS/foo.rpm",
        "cache/resolved/x86_64_v2/current.json",
        "cache/specs/x86_64_v2/current.json",
    ]
    assert files(state) == sorted([*kept, *current])
    # all of them with the current ones, like xcraft clean --reset
    remove(project, routine_removal(project, [keys], isos=set(), current=True))
    assert files(state) == kept
    # nor the source archives no package has, without a remote storage to fetch them again from
    removal, unfetchable = sources_removal(project)
    assert (removal, unfetchable) == ({}, 1)


def should_keep_what_was_used_recently_when_cleaning(project: Project) -> None:
    state, now = project.state, time.time()
    for path in ("cache/builds/one/x86_64_v2/foo/old", "cache/builds/one/x86_64_v2/foo/used",
                 "cache/builds/one/x86_64_v2/foo/current",
                 "cache/builds/key/x86_64_v2/foo/old", "cache/builds/key/x86_64_v2/foo/used",
                 "cache/isos/x86_64_v2/old", "cache/isos/x86_64_v2/used",
                 "build/old", "build/used", "build/unmarked", "ccache/old", "ccache/used", "dune-cache/old",
                 "cache/checks/old", "cache/rpms/unmarked", "repo/used", "tmp/old", "tmp/used"):  # fmt: skip
        (state / path).mkdir(parents=True)
        (state / path / "file").write_bytes(b"x" * 8192)
    for path in ("cache/specs/x86_64_v2/old.json", "cache/resolved/x86_64_v2/used.json", "logs/old.log",
                 "logs/used.log"):  # fmt: skip
        (state / path).parent.mkdir(parents=True, exist_ok=True)
        (state / path).write_text("{}")
    # the dates of the uses the directories do not tell, see Project.used(), and of the last build of a compiler cache
    for path in ("build/old", "build/used", "dune-cache/old", "cache/checks", "repo"):
        project.used(path)
    for name in ("old", "used"):
        (state / "ccache" / name / ccache.LAST_BUILD).write_text("")
    # the entries of a compiler cache still used, with ccache's own files, which are not entries
    written(state, [f"ccache/used/{path}" for path in ("0/1/oldR", "0/1/usedR", "0/1/stats", "ccache.conf")])
    for name in ("0/1/stats", "ccache.conf"):
        os.utime(state / "ccache/used" / name, (now - 86400, now - 86400))
    old = [p for p in state.rglob("*") if any(part.startswith("old") for part in p.relative_to(state).parts)]
    for path in [*old, state / "last-use/cache/checks"]:
        os.utime(path, (now - 86400, now - 86400))
    # the same for a dry run, which dates nothing
    dry = routine_removal(project, [{"foo": "current"}], isos=set(), retention=Retention(now - 3600))
    removal = routine_removal(project, [{"foo": "current"}], isos=set(), retention=Retention(now - 3600, record=True))
    assert dry == removal
    assert removed(project, removal) > 0
    assert sorted(p.relative_to(state).as_posix() for p in state.rglob("*") if "old" in p.name) == []
    assert sorted(p.relative_to(state).as_posix() for p in state.glob("*/*") if p.is_dir()) == [
        "build/unmarked", "build/used", "cache/builds", "cache/isos", "cache/resolved", "cache/rpms", "cache/specs",
        "ccache/used", "last-use/build", "last-use/cache", "last-use/dune-cache", "repo/used", "tmp/used",
    ]  # fmt: skip
    assert files(state / "ccache/used") == ["0/1/stats", "0/1/usedR", "ccache.conf", "file", ccache.LAST_BUILD]
    # with the uses of what had no date dated now, kept for the next cleanups
    assert (state / "last-use/build/unmarked").exists()
    assert (state / "last-use/cache/rpms").exists()
    assert routine_removal(project, [{"foo": "current"}], isos=set(), retention=Retention(now - 3600)) == {}


def should_estimate_a_build_from_its_previous_duration(project: Project) -> None:
    assert previous_duration(project, "foo") is None
    log = project.state / "cache/builds/one/x86_64_v2/foo/key/build.log"
    log.parent.mkdir(parents=True)
    log.write_text("Wrote: foo.rpm\n\nreal\t4m13.250s\nuser\t9m1.000s\n")
    assert previous_duration(project, "foo") == 253.25


def should_list_the_packages_queued_to_build(project: Project) -> None:
    assert queued(project) == []
    queue = project.state / "build/.queue"
    queue.parent.mkdir(parents=True)
    with queue.open("w") as running:  # the lock a running build holds on it
        fcntl.flock(running, fcntl.LOCK_EX)
        queue.write_text("foo\nbar\n")
        assert queued(project) == ["foo", "bar"]
    # its build is gone, even killed, without removing it: its process may be another one's pid now
    assert queued(project) == []


def should_only_empty_directories_xcraft_made(project: Project, tmp_path: Path) -> None:
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "notes.txt").write_text("precious")
    with pytest.raises(RepoError, match=r"isn't empty, and has no \.xcraft-output marker, so it isn't emptied"):
        fresh_dir(project, mine)
    assert (mine / "notes.txt").exists()
    project.state.mkdir()
    with pytest.raises(RepoError, match=r"has no \.xcraft-output marker"):
        fresh_dir(project, project.state / "../mine")  # in .xcraft/ by its name only
    for path in (tmp_path / "new", project.state / "repo"):  # new, or xcraft's
        fresh_dir(project, path)
        (path / "foo.rpm").write_text("")
        fresh_dir(project, path)  # its marker
        assert files(path) == [".xcraft-output"]
    other = tmp_path / "mirror"  # a repository, like a mirror: not xcraft's without its marker
    (other / "repodata").mkdir(parents=True)
    (other / "foo.rpm").write_text("")
    with pytest.raises(RepoError, match=r"has no \.xcraft-output marker"):
        fresh_dir(project, other)


def should_list_the_upstream_build_dependencies_to_publish(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = Binary(name="kernel-headers", evr="6.12-1", arch="x86_64_v2", provides=[], requires=[])
    project.packages = {"kernel": Package(name="kernel", binaries=[binary])}
    resolved = Resolved(image=["bash", "gcc", "kernel-headers"], buildroots={"xen": ["zlib-devel", "gcc"]})
    monkeypatch.setattr("xcraft.buildenv.resolution.resolve", lambda _: resolved)
    pin = Pin(evr="1-1", arch="x86_64_v2", sha256="ab" * 32, source="bash")
    lock = Lock(sources={"bash": "1-1"}, binaries={project.arch: {"bash": pin}}, runtime={project.arch: ["bash"]})
    save_lock(project, lock)
    assert build_dependencies(project) == ["gcc", "zlib-devel"]  # but ours, and those of the base repository


def should_reject_builds_unlike_what_the_spec_declares(project: Project, tmp_path: Path) -> None:
    binary = Binary(name="foo", evr="1.0-1", arch="x86_64", provides=["foo = 1.0-1"], requires=["bar >= 2"])
    debug = Binary(name="foo-debuginfo", evr="1.0-1", arch="x86_64", provides=[], requires=[])
    project.parsed = {"foo": Package(name="foo", binaries=[binary, debug])}
    made = {
        "foo": {"evr": "1.0-1", "arch": "x86_64", "provides": ["foo = 1.0-1", "libfoo.so.1()(64bit)"],
                "requires": ["bar >= 2", "libc.so.6()(64bit)"]},
        # the debug packages rpm splits while building
        "foo-tools-debuginfo": {"evr": "1.0-1", "arch": "x86_64", "provides": [], "requires": []},
    }  # fmt: skip
    (tmp_path / "made.json").write_text(json.dumps(made))
    check_made(project, "foo", tmp_path, suffix="")
    made["foo"] |= {"evr": "1.0-1.0.fix.1", "requires": ["libc.so.6()(64bit)"]}
    (tmp_path / "made.json").write_text(json.dumps({**made, "foo-extra": made["foo"]}))
    problems = (
        r"\+foo-extra; foo-1\.0-1\.0\.fix\.1\.x86_64 rather than 1\.0-1\.x86_64; foo without the requires bar >= 2"
    )
    with pytest.raises(BuildError, match=f"as parsed: {problems}, so the build fails"):
        check_made(project, "foo", tmp_path, suffix="")
    # the release suffix, %autorev, at the start of %dist, wherever the spec has it
    numbered = binary.model_copy(update={"evr": "1.0-1.xcpng", "provides": ["foo = 1.0-1.xcpng"]})
    project.parsed = {"foo": Package(name="foo", dist=".xcpng", binaries=[numbered, debug])}
    made["foo"] |= {"evr": "1.0-1+b2.xcpng", "provides": ["foo = 1.0-1+b2.xcpng"], "requires": ["bar >= 2"]}
    (tmp_path / "made.json").write_text(json.dumps(made))
    check_made(project, "foo", tmp_path, suffix="+b2")
    with pytest.raises(BuildError, match=r"foo-1\.0-1\+b2\.xcpng\.x86_64 rather than 1\.0-1\+b3\.xcpng\.x86_64"):
        check_made(project, "foo", tmp_path, suffix="+b3")
    # or at the end of the release, for the packages without %dist, like the one defining it
    numbered = binary.model_copy(update={"evr": "1.0-2.abc", "provides": ["foo = 1.0-2.abc"]})
    project.parsed = {"foo": Package(name="foo", dist=".xcpng", binaries=[numbered, debug])}
    made["foo"] |= {"evr": "1.0-2.abc+b2", "provides": ["foo = 1.0-2.abc+b2"]}
    (tmp_path / "made.json").write_text(json.dumps(made))
    check_made(project, "foo", tmp_path, suffix="+b2")
    # in the names including the release too
    for release, built in ((".xcpng", "+b2.xcpng"), ("", "+b2")):
        named = numbered.model_copy(
            update={
                "name": f"foo-rel_1.0_2.abc{release}",
                "autorev_name": f"foo-rel_1.0_2.abc%{{autorev}}{release}",  # as parsed
                "evr": f"1.0-2.abc{release}",
                "provides": [],
            }
        )
        project.parsed = {"foo": Package(name="foo", dist=".xcpng", binaries=[named])}
        named_made = {f"foo-rel_1.0_2.abc{built}": made["foo"] | {"evr": f"1.0-2.abc{built}", "provides": []}}
        (tmp_path / "made.json").write_text(json.dumps(named_made))
        check_made(project, "foo", tmp_path, suffix="+b2")


def should_resolve_what_rpm_generated_again_with_a_new_package_of_ours(project: Project) -> None:
    # ours replaces the upstream package of its name, whose requirements no longer count for what to record
    def binary(name: str) -> Binary:
        return Binary(name=name, evr="1.0-1", arch="x86_64", provides=[f"{name} = 1.0-1"], requires=[])

    project.parsed = {"foo": Package(name="foo", binaries=[binary("foo")])}
    context = resolution.rpm_deps_context(project, {})
    project.parsed |= {"foo-user": Package(name="foo-user", binaries=[binary("foo-user")])}
    assert resolution.rpm_deps_context(project, {}) != context


def should_record_what_rpm_generated_once_resolvable(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    build = cache_build(project, "foo", "key", signer, ("RPMS/x86_64/foo-1.0-1.x86_64.rpm",))
    binary = Binary(name="foo", evr="1.0-1", arch="x86_64", provides=["foo = 1.0-1"], requires=[])
    project.config.platforms = [project.platform]  # the one of the specs given
    project.parsed = {"foo": Package(name="foo", binaries=[binary])}
    # what cannot be recorded yet is kept as unresolved, to record it again next time
    monkeypatch.setattr(
        "xcraft.builds.checks.resolve_rpm_deps", lambda *_: Resolved(errors={"foo": "nothing provides libbar.so.1"})
    )
    assert not record_rpm_deps(project, ["foo"], {"foo": "key"})
    kept = json.loads((build / "rpm-deps.json").read_text())
    assert (kept["requires"], kept["provides"], kept["unresolved"]) == ({}, {}, ["foo"])
    generated = Resolved(requires={"foo": ["bar"]}, provides={"foo": ["foo = 1.0-1", "pkgconfig(foo) = 1.0"]})
    monkeypatch.setattr("xcraft.builds.checks.resolve_rpm_deps", lambda *_: generated)
    assert record_rpm_deps(project, ["foo"], {"foo": "key"})
    builds = load_builds(project)
    # not what the spec declares, and the versions as placeholders
    assert (builds.requires.shared, builds.provides.shared) == (
        {"foo": ["bar"]},
        {"foo": ["pkgconfig(foo) = %{version}"]},
    )
    monkeypatch.setattr("xcraft.builds.checks.resolve_rpm_deps", lambda *_: pytest.fail("recorded again"))
    assert not record_rpm_deps(project, ["foo"], {"foo": "key"})
    # unless damaged, like truncated, or not of its shape
    monkeypatch.setattr("xcraft.builds.checks.resolve_rpm_deps", lambda *_: generated)
    kept = json.loads((build / "rpm-deps.json").read_text())
    for damaged in ("{", "[]", json.dumps(kept | {"requires": None})):
        (build / "rpm-deps.json").write_text(damaged)
        record_rpm_deps(project, ["foo"], {"foo": "key"})
        assert json.loads((build / "rpm-deps.json").read_text()) == kept
    # but with a build of ours, which it may resolve to instead: a new one, or another of the same package
    baz = Binary(name="baz", evr="1.0-1", arch="x86_64", provides=[], requires=[])
    project.parsed = {"foo": Package(name="foo", binaries=[binary]), "baz": Package(name="baz", binaries=[baz])}
    for key, provider in (("first", "baz"), ("second", "bar")):
        cache_build(project, "baz", key, signer, ("RPMS/x86_64/baz-1.0-1.x86_64.rpm",))
        monkeypatch.setattr(
            "xcraft.builds.checks.resolve_rpm_deps",
            lambda *_, provider=provider: Resolved(requires={"foo": [provider]}),
        )
        assert record_rpm_deps(project, ["foo"], {"foo": "key", "baz": key})
        assert load_builds(project).requires.shared == {"foo": [provider]}


def should_wait_for_what_only_packages_of_ours_provide(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    cache_build(project, "foo", "key", signer, ("RPMS/x86_64/foo-1.0-1.x86_64.rpm",))
    foo = Binary(name="foo", evr="1.0-1", arch="x86_64", provides=[], requires=[])
    project.config.platforms = [project.platform]  # the one of the specs given
    missing = "\n".join(
        f"nothing provides {c} needed by foo-1.0-1.x86_64" for c in ("libbar.so.1", "pkgconfig(baz) >= 1.0")
    )
    monkeypatch.setattr("xcraft.builds.checks.resolve_rpm_deps", lambda *_: Resolved(errors={"foo": missing}))
    # by name, whatever the version, with the specs of the time: not when upstream may provide some
    for provided, waits in (
        (["libbar.so.1", "pkgconfig(baz) = 0.9"], {"foo": ["libbar.so.1", "pkgconfig(baz)"]}),
        (["libbar.so.1"], {}),
    ):
        bar = Binary(name="bar", evr="1.0-1", arch="x86_64", provides=provided, requires=[])
        project.parsed = {"foo": Package(name="foo", binaries=[foo]), "bar": Package(name="bar", binaries=[bar])}
        project.refresh()
        record_rpm_deps(project, ["foo"], {"foo": "key"})
        assert project.waits == waits


def should_record_providers_by_their_names_in_the_spec(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    # foo needs baz-rel, a package of ours named with its release
    keys = {"foo": "1" * 64 + "+b1", "baz": "2" * 64 + "+b3"}
    for name, rpm in (("foo", "foo-1.0-1+b1.x86_64.rpm"), ("baz", "baz-rel_1_1+b3-1.0-1+b3.x86_64.rpm")):
        cache_build(project, name, keys[name], signer, (f"RPMS/x86_64/{rpm}",))
    foo = Binary(name="foo", evr="1.0-1", arch="x86_64", provides=[], requires=[])
    named = Binary(name="baz-rel_1_1", autorev_name="baz-rel_1_1%{autorev}", evr="1.0-1", arch="x86_64", provides=[],
                requires=[])  # fmt: skip
    project.config.platforms = [project.platform]  # the one of the specs given
    project.parsed = {"foo": Package(name="foo", binaries=[foo]), "baz": Package(name="baz", binaries=[named])}
    monkeypatch.setattr(
        "xcraft.builds.checks.resolve_rpm_deps", lambda *_: Resolved(requires={"foo": ["baz-rel_1_1+b3"]})
    )
    assert record_rpm_deps(project, ["foo"], keys)
    # by its name in the spec, whatever its build
    assert load_builds(project).requires.shared == {"foo": ["baz-rel_1_1"]}


def ours_cached(
    project: Project, monkeypatch: pytest.MonkeyPatch, deps: dict[str, set[str]], cached: list[str], signer: Signer
) -> dict[str, str]:
    """Give `project` the packages of ours `deps`, see ours(), with their directories and the builds of `cached`, and
    return their keys: their builds only cache an empty build, signed by `signer`, and nothing is resolved, linted nor
    recorded, without containers.
    """
    project.signer = signer
    for name in deps:
        (project.root / "base" / name).mkdir(parents=True)
        (project.root / "base" / name / f"{name}.spec").write_text(name)
    project.config.platforms = [project.platform]  # the one of the dependencies given
    ours(project, monkeypatch, deps)
    monkeypatch.setattr(resolution, "prepare", lambda _: None)
    monkeypatch.setattr(lint, "findings", lambda *_, **__: {})
    monkeypatch.setattr(scheduler, "record_rpm_deps", lambda *_, **__: False)

    def built(run: scheduler._Run, name: str) -> scheduler.Result:
        cache_build(project, name, run.keys[name], signer)
        return scheduler.Result(name, "built")

    monkeypatch.setattr(scheduler._Run, "_launch", built)
    keys = cache_keys(project)
    for name in cached:
        cache_build(project, name, keys[name], signer)
    return keys


def should_fail_what_is_still_to_build_after_planning_again(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    ours_cached(project, monkeypatch, {"a": set()}, [], signer)
    # builds to make again each time, without finding anything new: no more plans
    monkeypatch.setattr(scheduler._Run, "build", lambda *_: [scheduler.Result("a", "again")])
    assert scheduler.build(project, ["a"])[0] == [scheduler.Result("a", "failed")]


def should_build_packages_as_they_were_when_the_builds_started(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    ours_cached(project, monkeypatch, {"a": set(), "c": {"a"}, "b": {"a", "c"}}, ["b"], signer)
    fake = scheduler._Run._launch

    def editing(run: scheduler._Run, name: str) -> scheduler.Result | scheduler._Started:
        if name == "c":  # a, which b depends on, edited meanwhile
            (project.root / "base/a/a.spec").write_text("a edited")
        return fake(run, name)

    monkeypatch.setattr(scheduler._Run, "_launch", editing)
    # the builds work on the packages as they were at the start: b fails, rather than b cached with the old a
    assert scheduler.build(project, ["b"])[0] == [
        scheduler.Result("a", "built"),
        scheduler.Result("c", "built"),
        scheduler.Result("b", "failed"),
    ]


def should_build_again_when_the_recording_after_the_builds_changes_a_key(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    keys = ours_cached(project, monkeypatch, {"a": set(), "b": {"a"}}, ["a", "b"], signer)

    def record(*_: object, quiet: bool = False, **__: bool) -> bool:
        # the last one, of the cached builds, finds what changes the build root of b
        if quiet:
            return False
        builds = load_builds(project)
        builds.buildrequires.shared["b"] = ["found"]
        save_builds(project, builds)
        return True

    monkeypatch.setattr(scheduler, "record_rpm_deps", record)
    results, after, _ = scheduler.build(project, ["b"])
    # b built again, with its new key, not cached
    assert results == [scheduler.Result("a", "cached"), scheduler.Result("b", "built")]
    assert after["a"] == keys["a"]
    assert after["b"] != keys["b"]


def should_build_again_when_a_recording_during_the_builds_changes_a_key(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    keys = ours_cached(project, monkeypatch, {"a": set(), "b": {"a"}, "c": {"b"}}, ["a", "b"], signer)
    fake = scheduler._Run._launch

    def recording(run: scheduler._Run, name: str) -> scheduler.Result | scheduler._Started:
        # what changes the build root of b, cached already, found during the build of c after it, like by another
        # command
        builds = load_builds(project)
        builds.buildrequires.shared["b"] = ["found"]
        save_builds(project, builds)
        return fake(run, name)

    monkeypatch.setattr(scheduler._Run, "_launch", recording)
    results, after, _ = scheduler.build(project, ["c"])
    # b built again, with its new key, not cached, and c against it
    assert results == [scheduler.Result("a", "cached"), scheduler.Result("b", "built"), scheduler.Result("c", "built")]
    assert after["b"] != keys["b"]


def should_build_again_when_stored_builds_have_former_keys(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler, "record_rpm_deps", lambda *_, **__: False)
    keys = {"a": "1" * 64, "b": "2" * 64}
    stored = {f"a/{keys['a']}": True, f"b/{'3' * 64}": True}
    results = {name: scheduler.Result(name, "stored") for name in keys}
    # b in the storage with the key it had then, not with the final one: fetched or built again
    run = scheduler._Run(project, hashes={}, keys=keys, autorev={}, results=results, stored=stored)
    assert run._recorded_again() == [scheduler.Result("a", "stored"), scheduler.Result("b", "again")]


def should_fail_on_a_dependency_cycle_found_during_the_builds(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler, "record_rpm_deps", lambda *_, **__: False)
    # a and b, skipped after each other, as the builds found that they need each other
    project.__dict__["planned_deps"] = {"a": {"b"}, "b": {"a"}}
    results = {name: scheduler.Result(name, "skipped") for name in "ab"}
    run = scheduler._Run(project, hashes={}, keys={"a": "1" * 64, "b": "2" * 64}, autorev={}, results=results)
    assert run._recorded_again() == [scheduler.Result("a", "again"), scheduler.Result("b", "again")]
    run.targets = ["a"]
    with pytest.raises(GraphError, match="dependency cycle: "):
        run._recorded_again()


def should_fail_when_the_recordings_keep_changing_the_keys(
    project: Project, monkeypatch: pytest.MonkeyPatch, signer: Signer
) -> None:
    ours_cached(project, monkeypatch, {"a": set()}, ["a"], signer)
    monkeypatch.setattr(scheduler, "record_rpm_deps", lambda *_, **__: True)
    with pytest.raises(BuildError, match="build keys keep changing"):
        scheduler.build(project, ["a"])
