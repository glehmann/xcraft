"""Importing packages: the history of their packaging repositories, and source RPMs, into import branches."""

from __future__ import annotations

import errno
import hashlib
import shutil
from typing import TYPE_CHECKING

import pytest

from tests import TOML, git, needs_git_lfs, xcraft
from xcraft.buildenv import container, resolution
from xcraft.packaging.importer import PackageImportError, import_history
from xcraft.project import Project

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = needs_git_lfs  # for the archives of the packaging repositories


def commit_files(repo: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "update")


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    """Create a packaging repository like those of xcp-ng-rpms: XS-9.0 has the source RPMs, merged into master."""
    repo = tmp_path / "rpms/foo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "master")
    commit_files(repo, {"README.md": "foo\n"})
    git(repo, "lfs", "install", "--local")
    git(repo, "lfs", "track", "*.tar.gz")
    commit_files(repo, {"SPECS/foo.spec": "Name: foo\n", "SOURCES/foo-1.0.tar.gz": "1.0\n", "SOURCES/a.patch": "a\n"})
    git(repo, "checkout", "-qb", "XS-9.0")
    commit_files(repo, {"SPECS/foo.spec": "Name: foo\nVersion: 2.0\n", "SOURCES/foo-1.0.tar.gz": "2.0\n"})
    git(repo, "checkout", "-q", "master")
    # a commit of GitHub's web interface, without the LF ending the message, of what is not imported
    (repo / ".github").mkdir()
    (repo / ".github/CODEOWNERS").write_text("* @owner\n")
    git(repo, "add", "-A")
    tree = git(repo, "write-tree")
    author = "Owner <owner@example.com> 1700000000 +0000"
    raw = f"tree {tree}\nparent {git(repo, 'rev-parse', 'HEAD')}\nauthor {author}\ncommitter {author}\n\nSet owner"
    commit = git(repo, "hash-object", "-t", "commit", "-w", "--stdin", input=raw)
    git(repo, "reset", "-q", commit)
    (repo / "SOURCES/b.patch").write_text("b\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Add b.patch")
    git(repo, "merge", "-q", "--no-edit", "XS-9.0")
    return repo


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    imports = '[import]\nbranches = ["master", "XS-9.0", "XS-10"]\nsrpm_branch = "XS-9.0"\n'
    imports += 'removed = ["Citrix_Logo_Black.png", "Citrix_Assets.tar.gz"]\n'
    (root / "xcraft.toml").write_text(f"{TOML}{imports}")
    git(root, "init", "-q", "-b", "master")
    for key, value in (("user.name", "Test User"), ("user.email", "test@example.com")):
        git(root, "config", key, value)
    git(root, "commit", "-q", "--allow-empty", "-m", "start")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "the project")
    monkeypatch.setenv("XCRAFT_PROJECT", str(root))
    return root


def should_import_the_history_of_a_packaging_repository(root: Path, upstream: Path) -> None:
    url = f"file://{upstream}"
    code, output = xcraft("import", "foo", "--url", url)
    assert code == 0, output
    master, xs = git(root, "rev-parse", "import/foo/master"), git(root, "rev-parse", "import/foo/XS-9.0")
    assert f"foo: import/foo/master at {master[:12]}\nfoo: import/foo/XS-9.0 at {xs[:12]}\n" in output  # not XS-10
    # the files of SPECS/ and SOURCES/ in the package, and the archives in the manifest, by the SHA-256 of LFS
    files = ["base/foo/a.patch", "base/foo/b.patch", "base/foo/foo.spec", "base/foo/sources"]
    assert git(root, "ls-tree", "-r", "--name-only", master).split() == files
    digest = hashlib.sha256(b"2.0\n").hexdigest()
    assert git(root, "show", f"{master}:base/foo/sources") == f"{digest}  foo-1.0.tar.gz"
    # its archive in the source cache, from git LFS, but not in the LFS objects of the project
    assert (Project.find().source_cache / digest / "foo-1.0.tar.gz").read_text() == "2.0\n"
    assert not list(root.glob(f".git/lfs/objects/*/*/{digest}"))
    # without the commits of the README and of the owner, from the first commit of the project
    assert git(root, "log", "--topo-order", "--format=%s", master).splitlines() == [
        "Merge branch 'XS-9.0'",
        "update",
        "Add b.patch",
        "update",
        "start",
    ]
    assert git(root, "merge-base", "--is-ancestor", xs, master) == ""
    origin = git(upstream, "rev-parse", "XS-9.0")
    assert git(root, "log", "-1", "--format=%B", xs).endswith(f"update\n\nImported-from: rpms/foo@{origin}")
    assert git(root, "for-each-ref", "refs/xcraft") == ""
    # a merge brings the package, with its history
    git(root, "merge", "-q", "--no-edit", "import/foo/master")
    assert git(root, "log", "--format=%s", "--", "base/foo/foo.spec").splitlines() == ["update", "update"]


def should_add_the_new_commits_when_importing_again(root: Path, upstream: Path) -> None:
    url = f"file://{upstream}"
    assert xcraft("import", "foo", "--url", url)[0] == 0
    master = git(root, "rev-parse", "import/foo/master")
    # the same commits, with the new ones on top
    commit_files(upstream, {"SPECS/foo.spec": "Name: foo\nVersion: 2.0\nRelease: 2\n"})
    assert import_history(Project.find(), root / "base/foo", url, ["master"]) == (
        {"master": git(root, "rev-parse", "import/foo/master")},
        [],
    )
    assert git(root, "rev-parse", "import/foo/master~") == master


def should_not_maintain_the_project_repository_after_each_fetch(
    root: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # which would repack it for each package imported
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))
    import_history(Project.find(), root / "base/foo", f"file://{upstream}", ["master"])
    assert "git fetch" in (trace := (tmp_path / "trace").read_text())
    assert "git maintenance run" not in trace


def should_refuse_to_import_none_of_the_branches(root: Path, upstream: Path) -> None:
    with pytest.raises(PackageImportError, match="none of the branches to import"):
        import_history(Project.find(), root / "base/foo", f"file://{upstream}", ["XS-10"])


def should_refuse_to_import_into_a_project_not_starting_with_an_empty_commit(root: Path, upstream: Path) -> None:
    git(root, "checkout", "-q", "--orphan", "other")
    git(root, "commit", "-qm", "not empty")
    with pytest.raises(PackageImportError, match="must start with an empty commit"):
        import_history(Project.find(), root / "base/foo", f"file://{upstream}", ["master"])


def source_rpm(tmp_path: Path, name: str, version: str) -> Path:
    """Build a source RPM of `name`, with an archive, a patch, and a logo and an archive to remove."""
    top = tmp_path / f"rpmbuild-{name}-{version}"
    (top / "SOURCES").mkdir(parents=True)
    (top / f"SOURCES/{name}-{version}.tar.gz").write_text(f"{version}\n")
    (top / "SOURCES/fix.patch").write_text("fix\n")
    (top / "SOURCES/Citrix_Logo_Black.png").write_text("logo\n")
    (top / "SOURCES/Citrix_Assets.tar.gz").write_text("assets\n")
    (top / f"{name}.spec").write_text(
        f"Name: {name}\nVersion: {version}\nRelease: 1\nSummary: {name}\nLicense: MIT\n"
        f"Source0: {name}-{version}.tar.gz\nSource1: Citrix_Logo_Black.png\n"
        f"Source2: Citrix_Assets.tar.gz\nPatch0: fix.patch\n%description\n{name}\n"
    )
    # in the build environment: rpmbuild is not on every host
    resolution.prepare(Project.find(), roots=False)
    container.run(
        Project.find(), "test-srpm", f"rpmbuild -bs -D '_topdir /top' /top/{name}.spec", volumes=[f"{top}:/top"]
    )
    return next((top / "SRPMS").glob("*.src.rpm"))


def should_import_a_source_rpm_on_top_of_the_imported_history(
    build_environment: Path, root: Path, upstream: Path, tmp_path: Path
) -> None:
    assert xcraft("import", "foo", "--url", f"file://{upstream}")[0] == 0
    before = git(root, "rev-parse", "import/foo/XS-9.0")
    srpm = source_rpm(tmp_path, "foo", "3.0")
    # its files are imported even when git ignores them, like with the user's excludes
    (root / ".git/info").mkdir(exist_ok=True)
    (root / ".git/info/exclude").write_text("*.patch\n")
    code, output = xcraft("import", str(srpm))
    assert code == 0, output
    commit = git(root, "rev-parse", "import/foo/XS-9.0")
    assert f"foo: import/foo/XS-9.0 at {commit[:12]}" in output
    assert git(root, "rev-parse", f"{commit}~") == before
    assert git(root, "ls-tree", "-r", "--name-only", commit).split() == [
        "base/foo/Citrix_Assets.tar.gz.deleted-by-XCP-ng.txt", "base/foo/Citrix_Logo_Black.png.deleted-by-XCP-ng.txt",
        "base/foo/fix.patch", "base/foo/foo.spec", "base/foo/sources",
    ]  # fmt: skip
    digest = hashlib.sha256(b"3.0\n").hexdigest()
    assert git(root, "show", f"{commit}:base/foo/sources") == f"{digest}  foo-3.0.tar.gz"
    assert (Project.find().source_cache / digest / "foo-3.0.tar.gz").exists()
    # neither in the manifest nor in the source cache, to push
    assert not list(Project.find().source_cache.glob("*/Citrix_Assets.tar.gz"))
    assert git(root, "log", "-1", "--format=%B", commit) == (
        f"Import {srpm.name}\n\nFiles deleted for legal reasons:\n - Citrix_Assets.tar.gz\n - Citrix_Logo_Black.png\n\n"
        "Signed-off-by: Test User <test@example.com>"
    )
    assert f"import/foo/XS-9.0 already contains the files from {srpm}" in xcraft("import", str(srpm))[1]
    # the history of XenServer's packaging repository cannot drop it, nor move the other branches without it
    master = git(root, "rev-parse", "import/foo/master")
    commit_files(upstream, {"SPECS/foo.spec": "Name: foo\nVersion: 1.1\n"})
    assert (
        "import/foo/XS-9.0 has commits that aren't imported"
        in xcraft("import", "foo", "--url", f"file://{upstream}")[1]
    )
    assert git(root, "rev-parse", "import/foo/XS-9.0") == commit
    assert git(root, "rev-parse", "import/foo/master") == master

    # a new package, from the first commit of the project, on another branch
    assert xcraft("import", str(source_rpm(tmp_path, "bar", "1.0")), "--branch", "vendor")[0] == 0
    assert git(root, "rev-parse", "import/bar/vendor~") == git(root, "rev-list", "--max-parents=0", "HEAD")
    assert git(root, "branch", "--list", "import/bar/*").split() == ["import/bar/vendor"]


def should_update_all_the_imported_packages_on_their_branches(root: Path, upstream: Path) -> None:
    assert xcraft("import", "foo", "--url", f"file://{upstream}")[0] == 0
    master = git(root, "rev-parse", "import/foo/master")
    commit_files(upstream, {"SPECS/foo.spec": "Name: foo\nVersion: 3.0\n"})
    git(root, "branch", "import/bar/vendor", "master")  # of source RPMs: not imported again
    # from xcp-ng-rpms by default: a file:// URL can stand for it
    code, output = xcraft("import", "--all", "--url", f"file://{upstream}")
    assert code == 0, output
    assert git(root, "rev-parse", "import/foo/master~") == master
    assert git(root, "branch", "--list", "import/bar/*").split() == ["import/bar/vendor"]
    # on the branches of its import branches, rather than those of [import]
    git(upstream, "checkout", "-qb", "ydi/9")
    assert xcraft("import", "foo", "--url", f"file://{upstream}", "--branch", "ydi/9")[0] == 0
    git(root, "branch", "-qD", "import/foo/master", "import/foo/XS-9.0")
    commit_files(upstream, {"SPECS/foo.spec": "Name: foo\nVersion: 4.0\n"})
    ydi = git(root, "rev-parse", "import/foo/ydi/9")
    code, output = xcraft("import", "--all", "--url", f"file://{upstream}")
    assert code == 0, output
    assert git(root, "rev-parse", "import/foo/ydi/9~") == ydi
    assert git(root, "branch", "--list", "import/foo/*").split() == ["import/foo/ydi/9"]


def should_import_repositories_of_other_layouts(root: Path, tmp_path: Path) -> None:
    # like Fedora's dist-git, whose archives are in its lookaside cache, then with them in git LFS, then like those of
    # xcp-ng-rpms
    upstream = tmp_path / "rpms/bar"
    upstream.mkdir(parents=True)
    git(upstream, "init", "-q", "-b", "master")
    commit_files(upstream, {
        "bar.spec": "Name: bar\n", "a.patch": "a\n", "sources": "SHA512 (bar-1.0.tar.gz) = 00\n",
        "Makefile": "include ../common/Makefile.common\n", ".gitignore": "/bar-1.0/\n", "tests/test.sh": "true\n",
    })  # fmt: skip
    git(upstream, "lfs", "install", "--local")
    git(upstream, "lfs", "track", "*.tar.gz")
    commit_files(upstream, {"README.md": "bar\n", ".github/CODEOWNERS": "* @owner\n", "bar-1.0.tar.gz": "1.0\n"})
    (upstream / "SPECS").mkdir()
    git(upstream, "mv", "bar.spec", "SPECS/bar.spec")
    commit_files(upstream, {"SOURCES/a.patch": "a\n", "SOURCES/b.patch": "b\n"})
    # a submodule out of them, whose commit the repository does not have: ignored
    git(upstream, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},deps")
    git(upstream, "commit", "-qm", "Add a submodule")
    heads, _ = import_history(Project.find(), root / "base/bar", f"file://{upstream}", ["master"])
    commits = git(root, "rev-list", "--reverse", heads["master"]).split()[1:]  # but the first commit of the project
    digest = hashlib.sha256(b"1.0\n").hexdigest()
    assert [git(root, "ls-tree", "-r", "--name-only", c).split() for c in commits] == [
        ["base/bar/a.patch", "base/bar/bar.spec"],
        ["base/bar/a.patch", "base/bar/bar.spec", "base/bar/sources"],
        ["base/bar/a.patch", "base/bar/b.patch", "base/bar/bar.spec"],
    ]
    assert git(root, "show", f"{commits[1]}:base/bar/sources") == f"{digest}  bar-1.0.tar.gz"


def should_reject_invalid_import_arguments(root: Path, upstream: Path) -> None:
    assert "Specify a package name or source RPM" in xcraft("import")[1]
    assert "Choose either --all or explicit package names" in xcraft("import", "a", "--all")[1]
    assert "No previously imported repository histories" in xcraft("import", "--all")[1]
    assert "Specify exactly one package with --url" in xcraft("import", "a", "b", "--url", "x")[1]
    assert "Invalid package names: '..'" in xcraft("import", "..", "--url", "x")[1]
    output = xcraft("import", "foo", "--url", f"file://{upstream}", "--repo", "xostor")[1]
    assert "Unknown project repository: xostor. Choose from: base" in output


def should_import_into_the_given_repository_of_the_project(root: Path, upstream: Path) -> None:
    (root / "xcraft.toml").write_text(f'repositories = ["base", "xostor"]\n{(root / "xcraft.toml").read_text()}')
    code, output = xcraft("import", "foo", "--url", f"file://{upstream}", "--repo", "xostor", "--branch", "XS-9.0")
    assert code == 0, output
    assert git(root, "ls-tree", "--name-only", "import/foo/XS-9.0") == "xostor"
    assert git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/import") == "import/foo/XS-9.0"


def should_refuse_links_to_files_out_of_the_package(root: Path, upstream: Path, tmp_path: Path) -> None:
    # to a file of the host, which the builds would read
    (tmp_path / "secret").write_text("secret")
    (upstream / "SOURCES/key").symlink_to(tmp_path / "secret")
    git(upstream, "add", "-A")
    git(upstream, "commit", "-qm", "link")
    code, output = xcraft("import", "foo", "--url", f"file://{upstream}")
    assert code != 0
    assert "SOURCES/key of " in output
    assert "isn't a regular file, so it isn't imported" in output
    assert git(root, "for-each-ref", "refs/heads/import") == ""


def should_import_nothing_from_a_repository_without_files(root: Path, tmp_path: Path) -> None:
    upstream = tmp_path / "rpms/empty"
    upstream.mkdir(parents=True)
    git(upstream, "init", "-q", "-b", "master")
    git(upstream, "commit", "-q", "--allow-empty", "-m", "nothing yet")
    assert import_history(Project.find(), root / "base/empty", f"file://{upstream}", ["master"]) == ({}, [])


def should_import_again_after_the_copy_of_an_archive_was_interrupted(
    root: Path, upstream: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def filling_the_disk(src: Path, dst: Path, **_: bool) -> None:
        dst.write_bytes(src.read_bytes()[:1])
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copyfile", filling_the_disk)
        assert xcraft("import", "foo", "--url", f"file://{upstream}")[0] != 0
    code, output = xcraft("import", "foo", "--url", f"file://{upstream}")
    assert code == 0, output
    archive = Project.find().source_cache / hashlib.sha256(b"2.0\n").hexdigest() / "foo-1.0.tar.gz"
    assert archive.read_text() == "2.0\n"


def should_warn_about_archives_that_cannot_be_found(root: Path, upstream: Path) -> None:
    # an archive whose LFS object is gone, listed, but the others cached
    commit_files(upstream, {"SOURCES/foo-3.0.tar.gz": "3.0\n"})
    digest = hashlib.sha256(b"3.0\n").hexdigest()
    next(upstream.glob(f".git/lfs/objects/*/*/{digest}")).unlink()
    code, output = xcraft("import", "foo", "--url", f"file://{upstream}", "--branch", "master")
    assert code == 0, output
    assert "foo: builds cannot retrieve foo-3.0.tar.gz." in output
    assert "missing from the source cache, remote storage and Git LFS" in output
    assert (Project.find().source_cache / hashlib.sha256(b"2.0\n").hexdigest() / "foo-1.0.tar.gz").exists()
