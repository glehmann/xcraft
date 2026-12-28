"""Packages linked to their source trees, the git trees of their projects: xcraft link and xcraft unlink."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests import commit_base, copy_project, git, xcraft
from xcraft.machines import builders
from xcraft.packaging.links import ARCHIVE, LinkError, links, spec_text
from xcraft.project import Project

SPEC = """\
Name: trivial
Version: 1.0
Release: 1%{?dist}
Summary: Trivial test package, from its sources
License: MIT
BuildArch: noarch
Source0: trivial-1.0.tar.gz
Patch0: 0001-fix.patch

%description
Trivial package, built from its sources.

%prep
%autosetup -p1

%build
# what the previous build left: the directory of the sources is kept
test -e built-before && cp built-before kept.txt || echo first > kept.txt
touch built-before
cp hello.in hello.txt

%install
mkdir -p %{buildroot}/usr/share/%{name}
cp hello.txt kept.txt %{buildroot}/usr/share/%{name}/

%files
/usr/share/%{name}

%changelog
* Mon Jul 10 2026 Test User <test@example.com> - 1.0-1
- Initial package
"""


def should_unpack_the_tree_instead_of_the_sources_and_patches() -> None:
    spec = spec_text(SPEC.replace("%autosetup -p1", "%setup -q\n%patch -P0 -p1\n%autopatch -p1"))
    assert f"Source0: {ARCHIVE}\n" in spec
    assert "Patch" not in spec
    assert "%patch" not in spec
    assert "%autopatch" not in spec
    assert ": xcraft sync %{SOURCE0} %{_builddir}/%{name}-%{version}\n%setup -q -T -D -n %{name}-%{version}\n" in spec
    assert "cp hello.in hello.txt" in spec  # the rest as it is
    # in the directory of the builds of the package, for the cache of the compilers
    assert "%setup -q -T -D -n linux-%{usver}\n" in spec_text(SPEC.replace("-p1", "-p1 -n linux-%{usver}"))
    assert "%setup -q -T -D -n src\n" in spec_text(SPEC.replace("%autosetup -p1", "%setup -qn src"))
    # those of each branch of an %if, with the other archives they unpack, not those of -T, unpacking these only;
    # and their main archives and patches, indented or not
    prep = "%if 0%{?commit:1}\n%setup -q -n a -a 1\n%else\n%setup -q -n b -a 1\n%endif\n%setup -q -D -T -n b -a 2"
    sources = "%if 0%{?commit:1}\nSource: a.tar.gz\n%else\n  Source0: b.tar.gz\n  Patch1: c.patch\n%endif"
    spec = spec_text(SPEC.replace("%autosetup -p1", prep).replace("Source0: trivial-1.0.tar.gz", sources))
    assert spec.count(f"Source0: {ARCHIVE}\n") == 2
    assert "c.patch" not in spec
    assert "%setup -q -T -D -n a -a 1\n" in spec
    assert "%setup -q -T -D -n b -a 1\n" in spec
    assert "%setup -q -D -T -n b -a 2\n" in spec
    assert spec.count(": xcraft sync %{SOURCE0}") == 2
    # the old syntax of %patch too
    assert "%patch" not in spec_text(SPEC.replace("%autosetup -p1", "%setup -q\n%patch0 -p1"))
    # without %setup: nothing to replace with the tree
    with pytest.raises(LinkError, match="its %prep has no %setup nor %autosetup"):
        spec_text(SPEC.replace("%autosetup -p1\n", ""))


@pytest.fixture
def root(root: Path) -> Path:
    """Return the project, on a branch of its main one, with trivial built from its sources."""
    (root / "base/trivial/trivial.spec").write_text(SPEC)
    # the main archive, which the tree replaces, is nowhere
    (root / "base/trivial/sources").write_text(f"{'a' * 64}  trivial-1.0.tar.gz\n")
    (root / "base/trivial/0001-fix.patch").write_text("not applied: the tree has its patches\n")
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    return root


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """Return the git tree of the project of trivial, at its tag."""
    tree = tmp_path / "trivial"
    tree.mkdir()
    git(tree, "init", "-q", "-b", "main")
    (tree / "hello.in").write_text("hello from the tree\n")
    (tree / "unchanged.in").write_text("unchanged\n")
    git(tree, "add", ".")
    git(tree, "commit", "-qm", "first")
    git(tree, "tag", "v1.0")
    return tree


def should_build_from_the_tree_as_it_is(root: Path, tree: Path) -> None:
    builds = (root / "xcraft.builds").read_text()
    sources = root / ".xcraft/build/trivial/BUILD/trivial-1.0"
    sources.mkdir(parents=True)
    (sources / "configure").write_text("left by a failed build\n")
    code, output = xcraft("link", str(tree))
    assert code == 0, output
    assert f"trivial: linked to {tree}" in output
    code, output = xcraft("link")
    assert code == 0, output
    assert f"trivial ← {tree} v1.0" in output
    (tree / "config").write_text("a file\n")
    for name in ("first", "second"):
        (tree / name).mkdir()
        (tree / name / "file").write_text(f"{name}\n")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert not (sources / "configure").exists()
    assert (sources / "hello.txt").read_text() == "hello from the tree\n"
    assert (sources / "kept.txt").read_text() == "first\n"
    unchanged = (sources / "unchanged.in").stat().st_mtime_ns
    # its files as they are, committed or not, untracked ones too, but those git ignores, in the directory kept
    (tree / "hello.in").write_text("hello, edited\n")
    (tree / "new.in").write_text("new\n")
    (tree / ".gitignore").write_text("*.o\n")
    (tree / "ignored.o").write_text("ignored\n")
    # a file now a directory, and a directory a link to another one
    (tree / "config").unlink()
    (tree / "config").mkdir()
    (tree / "config/defaults").write_text("a directory\n")
    shutil.rmtree(tree / "first")
    (tree / "first").symlink_to("second")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert "✓ trivial built" in output
    assert (sources / "hello.txt").read_text() == "hello, edited\n"
    assert (sources / "kept.txt").read_text() == ""  # from built-before, of the previous build
    assert (sources / "new.in").exists()
    assert not (sources / "ignored.o").exists()
    assert (sources / "config/defaults").read_text() == "a directory\n"
    assert (sources / "first").is_symlink()
    assert (sources / "second/file").read_text() == "second\n"
    assert (sources / "unchanged.in").stat().st_mtime_ns == unchanged
    # the same files: cached
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert "✓ trivial built" not in output
    # removed from the tree, from the directory too
    (tree / "new.in").unlink()
    assert xcraft("build", "trivial")[0] == 0
    assert not (sources / "new.in").exists()
    # never in the build IDs, which are of git
    assert (root / "xcraft.builds").read_text() == builds


def should_need_the_other_archives_than_the_one_the_tree_replaces(root: Path, tree: Path) -> None:
    assert xcraft("link", str(tree))[0] == 0
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("Patch0:", "Source1: data.tar.gz\nPatch0:"))
    (root / "base/trivial/sources").write_text(f"{'a' * 64}  trivial-1.0.tar.gz\n{'b' * 64}  data.tar.gz\n")
    code, output = xcraft("build", "trivial")
    assert code == 1, output
    assert "data.tar.gz is not in the source cache" in " ".join(output.split())


def should_build_from_the_tree_on_a_builder(root: Path, tree: Path, builder: Path, build_environment: Path) -> None:
    # the builder having the caches of the build environment already, like after its first build
    copy = builder / builders.ROOT / Project.find().id
    copy_project(copy, build_environment)
    sources = copy / ".xcraft/build/trivial/BUILD/trivial-1.0"
    # a worktree, of a repository the builder does not have, with a file git has and ignores, and one it ignores here
    # only
    git(tree, "worktree", "add", "-q", str(worktree := tree.with_name("worktree")))
    gitdir = Path((worktree / ".git").read_text().removeprefix("gitdir: ").strip())
    (worktree / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, worktree)}\n")
    (worktree / "kept.o").write_text("kept\n")
    git(worktree, "add", ".")
    git(worktree, "commit", "-qm", "kept.o")
    (worktree / ".gitignore").write_text("*.o\n")
    (tree / ".git/info").mkdir(exist_ok=True)
    (tree / ".git/info/exclude").write_text("scratch\n")
    (worktree / "scratch").write_text("scratch\n")
    tree = worktree
    assert xcraft("link", str(tree), "--package", "trivial")[0] == 0
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert (sources / "hello.txt").read_text() == "hello from the tree\n"
    assert (sources / "kept.o").exists()
    assert not (sources / "scratch").exists()
    # built there under the key it has here: the tree the same commit there
    assert " ready" in xcraft("status", "--full", "trivial")[1]
    # its files as they are, committed or not
    (tree / "hello.in").write_text("hello, edited\n")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert (sources / "hello.txt").read_text() == "hello, edited\n"
    assert (sources / "kept.txt").read_text() == ""  # from built-before, of the previous build
    assert " ready" in xcraft("status", "--full", "trivial")[1]
    # linked to nothing anymore there either
    assert xcraft("unlink")[0] == 0
    xcraft("build", "trivial")  # from the sources of the spec, which the project lacks
    assert not (copy / ".xcraft/links.json").exists()
    # linked again, nothing is left of what was built there meanwhile
    sources.mkdir(parents=True, exist_ok=True)
    (sources / "configure").write_text("left by a failed build\n")
    assert xcraft("link", str(tree), "--package", "trivial")[0] == 0
    (tree / "hello.in").write_text("hello, linked again\n")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert (sources / "hello.txt").read_text() == "hello, linked again\n"
    assert (sources / "kept.txt").read_text() == "first\n"
    assert not (sources / "configure").exists()


def _wait_for(path: Path) -> None:
    """Wait until `path` exists, made by the other side of a test."""
    deadline = time.monotonic() + 300
    while not path.exists():
        assert time.monotonic() < deadline, f"no {path}"
        time.sleep(0.1)


def _edited_once(opened: Path, tree: Path) -> threading.Thread:
    """Start editing hello.in of `tree` once `opened` exists, the shell open."""

    def edit() -> None:
        _wait_for(opened)
        (tree / "hello.in").write_text("hello, edited in the shell\n")
        opened.with_name("edited").touch()

    thread = threading.Thread(target=edit)
    thread.start()
    return thread


def _shell(typed: str) -> tuple[int, str]:
    """Run xcraft shell trivial in a terminal, typing `typed` once it shows how to build."""
    terminal, shell_side = os.openpty()

    def type_once_shown() -> None:
        shown = b""
        with contextlib.suppress(OSError):  # the terminal closed
            while b"to build" not in shown:
                shown += os.read(terminal, 4096)
            os.write(terminal, typed.encode())
            while os.read(terminal, 4096):
                pass

    typing = threading.Thread(target=type_once_shown, daemon=True)
    typing.start()
    saved = os.dup(0), os.dup(1)
    os.dup2(shell_side, 0)
    os.dup2(shell_side, 1)
    try:
        return xcraft("shell", "trivial")
    finally:
        os.dup2(saved[0], 0)
        os.dup2(saved[1], 1)
        for fd in (*saved, shell_side, terminal):
            os.close(fd)


def should_build_the_tree_as_it_is_for_each_rpmbuild_of_the_shell(root: Path, tree: Path) -> None:
    assert xcraft("link", str(tree))[0] == 0
    build = root / ".xcraft/build/trivial"
    edit = _edited_once(build / "opened", tree)
    # edited once the shell is open, then built by its rpmbuild, on one line, and again, from what it left
    code, output = _shell(
        "touch /build/opened; while [ ! -e /build/edited ]; do sleep 0.1; done;"
        " for n in 1 2; do rpmbuild -ba SPECS/trivial.spec </dev/null >/dev/null 2>&1; done; exit\n"
    )
    edit.join()
    assert code == 0, output
    sources = build / "BUILD/trivial-1.0"
    assert (sources / "hello.txt").read_text() == "hello, edited in the shell\n"
    assert (sources / "kept.txt").read_text() == ""  # from built-before, of the first build


def should_build_the_tree_as_it_is_for_each_rpmbuild_of_the_shell_of_a_builder(
    root: Path, tree: Path, builder: Path, build_environment: Path
) -> None:
    assert xcraft("link", str(tree))[0] == 0
    copy = builder / builders.ROOT / Project.find().id
    copy_project(copy, build_environment)
    build = copy / ".xcraft/build/trivial"

    other = tree.with_name("other")
    git(tree, "worktree", "add", "-q", str(other))
    (other / "hello.in").write_text("hello from the other tree\n")

    def change_links_once_built() -> None:
        for done, then, command in (
            ("built", "relinked", ["link", str(other), "--package", "trivial"]),
            ("refused", "unlinked", ["unlink"]),
        ):
            _wait_for(build / done)
            subprocess.run([sys.executable, "-m", "xcraft", *command], check=True, capture_output=True)
            (build / then).touch()

    edit, change = _edited_once(build / "opened", tree), threading.Thread(target=change_links_once_built)
    change.start()
    # built as edited just before, then not at all, rather than as it was, or as another tree is, in its directory
    code, output = _shell(
        "touch /build/opened; while [ ! -e /build/edited ]; do sleep 0.1; done;"
        " rpmbuild -ba SPECS/trivial.spec </dev/null >/dev/null 2>&1; touch /build/built;"
        " while [ ! -e /build/relinked ]; do sleep 0.1; done;"
        " rpmbuild -ba SPECS/trivial.spec </dev/null 2>/build/error >/dev/null || touch /build/refused;"
        " while [ ! -e /build/unlinked ]; do sleep 0.1; done;"
        " rpmbuild -ba SPECS/trivial.spec </dev/null 2>>/build/error >/dev/null || touch /build/failed; exit\n"
    )
    edit.join()
    change.join()
    assert code == 0, output
    assert (build / "BUILD/trivial-1.0/hello.txt").read_text() == "hello, edited in the shell\n"
    assert (build / "error").read_text().splitlines() == [
        f"trivial is now linked to {other} rather than {tree}. Run the xcraft command again, like xcraft shell.",
        f"trivial is no longer linked to {tree}. Run the xcraft command again, like xcraft shell.",
    ]
    assert (build / "failed").exists()


def should_not_change_the_links_under_a_build_or_a_shell(root: Path, tree: Path) -> None:
    def run(*args: str) -> tuple[int, str]:
        """Run xcraft in a process of its own, which does not hold the project."""
        found = subprocess.run([sys.executable, "-m", "xcraft", *args], capture_output=True, text=True, check=False)
        return found.returncode, found.stdout + found.stderr

    (spec := root / ".xcraft/build/trivial/SPECS/trivial.spec").parent.mkdir(parents=True)
    spec.write_text("edited in the shell\n")
    held = "another xcraft command is building or changing this project"
    with Project.find().exclusive():
        code, output = run("link", str(tree))
    assert code == 1, output
    assert held in " ".join(output.split())
    assert spec.exists()
    assert links(Project.find()) == {}
    assert run("link", str(tree))[0] == 0
    assert not spec.exists()
    with Project.find().exclusive():
        code, output = run("unlink")
    assert code == 1, output
    assert held in " ".join(output.split())
    assert links(Project.find()) == {"trivial": tree}
    # linked to another tree: nothing is left of the first one
    (left := root / ".xcraft/build/trivial/BUILD/left").mkdir(parents=True)
    assert run("link", str(tree))[0] == 0
    assert left.exists()
    git(tree, "worktree", "add", "-q", str(other := tree.with_name("other")))
    code, output = run("link", str(other), "--package", "trivial")
    assert code == 0, output
    assert not left.exists()


def should_refuse_final_builds_until_unlinked(root: Path, tree: Path) -> None:
    # which the development builds make, to sign the final ones with
    assert xcraft("key", "create", "--name", "test")[0] == 0
    assert xcraft("link", str(tree))[0] == 0
    code, output = xcraft("build", "--final", "trivial")
    assert code == 1, output
    assert (
        "These packages use linked source trees, so they can't be used for final builds: trivial. "
        "To switch back to the packaged sources, run xcraft unlink trivial" in " ".join(output.split())
    )
    code, output = xcraft("unlink")
    assert code == 0, output
    assert "Unlinked packages: trivial" in output
    assert xcraft("link")[1].endswith("No packages are linked.\n")


def should_reject_trees_and_packages_it_cannot_link(root: Path, tmp_path: Path) -> None:
    code, output = xcraft("link", str(tmp_path))
    assert code == 2
    assert "is not a Git working tree" in re.sub(r"[│\s]+", " ", output)
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    code, output = xcraft("link", str(other))
    assert code == 2
    assert "No package matches repository other. Specify the package with --package" in re.sub(r"[│\s]+", " ", output)
    code, output = xcraft("unlink", "trivial")
    assert code == 2
    assert "These packages have no linked source tree: trivial" in re.sub(r"[│\s]+", " ", output)
