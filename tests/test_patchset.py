"""Patchsets: the patches of a package exported from the branch of its source repository, into its spec."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from tests import commit_base, git, write_spec, xcraft
from xcraft.packages import Binary, Package
from xcraft.packaging import specs
from xcraft.packaging.patchset import BEGIN, END, PatchsetError, guess_base, guess_package, repo_name, update_patchset
from xcraft.project import Project

if TYPE_CHECKING:
    from pathlib import Path

SPEC = """\
Name: foo
Version: 1.0
Source0: foo-1.0.tar.gz
Patch0: upstream-fix.patch
# XCP-ng patches, exported by hand
Patch1000: 0001-first-change.patch
Patch1001: 0002-second-change.patch

%prep
%autosetup -p1
"""


def commit(repo: Path, subject: str) -> None:
    (repo / "file").write_text(f"{(repo / 'file').read_text() if (repo / 'file').exists() else ''}{subject}\n")
    git(repo, "add", "file")
    git(repo, "commit", "-qm", subject)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "foo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    commit(repo, "upstream")
    git(repo, "tag", "v1.0")
    git(repo, "checkout", "-qb", "1.0-xcpng")
    commit(repo, "first change")
    commit(repo, "second change")
    return repo


@pytest.fixture
def pkg(tmp_path: Path, repo: Path) -> Path:
    pkg = tmp_path / "specs/foo"
    pkg.mkdir(parents=True)
    (pkg / "foo.spec").write_text(SPEC)
    for name, subject, ref in (
        ("0001-first-change.patch", "first change", "HEAD~1"),
        ("0002-second-change.patch", "second change", "HEAD"),
    ):
        header = git(repo, "log", "-1", "--format=From: %an <%ae>%nDate: %aD", ref)
        (pkg / name).write_text(
            f"From 1234 Mon Sep 17 00:00:00 2001\n{header}\nSubject: [PATCH] {subject}\n\nold export\n"
        )
    (pkg / "upstream-fix.patch").write_text("Subject: [PATCH] upstream fix\n")
    return pkg


def patches(spec: str) -> list[tuple[str, str]]:
    return [(m[1], m[2]) for m in re.finditer(r"^Patch(\d+): (\S+)$", spec, re.MULTILINE)]


def should_replace_the_patches_exported_by_hand(repo: Path, pkg: Path) -> None:
    result = update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)
    assert result.replaced == ["0001-first-change.patch", "0002-second-change.patch"]
    spec = (pkg / "foo.spec").read_text()
    assert patches(spec) == [
        ("0", "upstream-fix.patch"),
        ("1000", "0001-first-change.patch"),
        ("1001", "0002-second-change.patch"),
    ]
    head = git(repo, "rev-parse", "--short=12", "HEAD")
    assert f"{BEGIN}{repo} 1.0-xcpng v1.0..{head}\n" in spec  # no origin remote: its path
    assert spec.count(END) == 1
    assert "# XCP-ng patches, exported by hand\n" in spec  # comments are kept
    assert "From 0000000000000000000000000000000000000000" in (pkg / "0001-first-change.patch").read_text()


def should_replace_other_patches_of_the_same_subjects_only_to_adopt_them(repo: Path, pkg: Path) -> None:
    other = "From: Other <other@example.com>\nSubject: [PATCH] second change\n\nanother change\n"
    (pkg / "0002-second-change.patch").write_text(other)
    with pytest.raises(PatchsetError, match=r"not of their authors and dates: 0002-second-change\.patch; --adopt"):
        update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)
    assert (pkg / "0002-second-change.patch").read_text() == other
    assert (pkg / "foo.spec").read_text() == SPEC
    result = update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000, adopt=True)
    assert result.replaced == ["0001-first-change.patch", "0002-second-change.patch"]
    assert "another change" not in (pkg / "0002-second-change.patch").read_text()


def should_replace_the_patches_changed_by_a_rebase(repo: Path, pkg: Path) -> None:
    update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    # of a file with CRLF line endings, not in UTF-8, which its patch keeps as they are
    (repo / "dos").write_bytes(b"caf\xe9\r\n")
    git(repo, "add", "dos")
    commit(repo, "third change")
    result = update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)
    assert (result.added, result.removed) == (["0002-third-change.patch"], ["0002-second-change.patch"])
    assert b"\n+caf\xe9\r\n" in (pkg / "0002-third-change.patch").read_bytes()
    # a byte out of UTF-8 changed, which is a change of the patch
    (repo / "dos").write_bytes(b"caf\xf1\r\n")
    git(repo, "commit", "-qa", "--amend", "--no-edit")
    assert update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000).updated == ["0002-third-change.patch"]
    # and its line endings only
    (repo / "dos").write_bytes(b"caf\xf1\n")
    git(repo, "commit", "-qa", "--amend", "--no-edit")
    assert update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000).updated == ["0002-third-change.patch"]
    assert sorted(p.name for p in pkg.iterdir()) == [
        "0001-first-change.patch",
        "0002-third-change.patch",
        "foo.spec",
        "upstream-fix.patch",
    ]
    assert patches((pkg / "foo.spec").read_text())[1:] == [
        ("1000", "0001-first-change.patch"),
        ("1001", "0002-third-change.patch"),
    ]


def should_export_the_same_patches_whatever_the_git_configuration(
    repo: Path, pkg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a change whose hunks differ by diff algorithm
    for lines, subject in (("zx{}xy", "third change"), ("xz}{}", "fourth change")):
        (repo / "algo").write_text("".join(f"{line}\n" for line in lines))
        git(repo, "add", "algo")
        git(repo, "commit", "-qm", subject)
    update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)
    exported = {p.name: p.read_bytes() for p in pkg.glob("*.patch")}
    assert b"file | 1 +" not in exported["0001-first-change.patch"]  # without the diffstat
    config = {
        "core.abbrev": "20",
        "diff.algorithm": "patience",
        "diff.noprefix": "true",
        "diff.mnemonicPrefix": "true",
        "diff.renames": "copies",
        "format.signature": "a signature",
        "format.numbered": "true",
        "format.coverLetter": "true",
        "format.subjectPrefix": "PATCH xen",
        "format.signOff": "true",
        "format.thread": "true",
        "format.attach": "true",
        "format.to": "list@example.com",
        "format.cc": "copy@example.com",
        "format.headers": "X-Header: value",
        "format.suffix": ".txt",
        "format.from": "Exporter <exporter@example.com>",
        "format.useAutoBase": "whenAble",
        "format.filenameMaxLength": "12",
        "format.noprefix": "true",
        "format.notes": "true",
        "format.encodeEmailHeaders": "false",
    }
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(config)))
    for i, (key, value) in enumerate(config.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)
    update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)
    assert {p.name: p.read_bytes() for p in pkg.glob("*.patch")} == exported


def should_refuse_to_overwrite_what_is_not_its_own(repo: Path, pkg: Path) -> None:
    (pkg / "foo.spec").write_text(SPEC.replace("Patch1001: 0002", "Patch1002: 0002").replace("0002-second", "other"))
    with pytest.raises(PatchsetError, match="patch numbers 1001-1002 are used by other patches"):
        update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1001)
    # an unrelated patch with the name of an exported one
    (pkg / "foo.spec").write_text(SPEC)
    (pkg / "0001-first-change.patch").write_text("Subject: [PATCH] unrelated\n")
    with pytest.raises(PatchsetError, match=r"would overwrite files of the package .*: 0001-first-change\.patch"):
        update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 2000)
    assert (pkg / "0001-first-change.patch").read_text() == "Subject: [PATCH] unrelated\n"
    assert (pkg / "foo.spec").read_text() == SPEC
    # but one the spec does not use anymore, like a patch dropped from it, is overwritten
    (pkg / "foo.spec").write_text(SPEC.replace("Patch1000: 0001-first-change.patch\n", ""))
    update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 2000)
    assert "unrelated" not in (pkg / "0001-first-change.patch").read_text()


def should_refuse_specs_it_cannot_update(repo: Path, pkg: Path) -> None:
    # with the start of a patchset, but not its end
    (pkg / "foo.spec").write_text(SPEC.replace("Patch1000", f"{BEGIN}origin branch v1.0..abc\nPatch1000"))
    with pytest.raises(PatchsetError, match="has no 'end of xcraft patchset'"):
        update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)


def should_check_that_rpm_applies_the_patches_for_each_target(root: Path, repo: Path) -> None:
    write_spec(root, "foo")
    spec = root / "base/foo/foo.spec"
    # the main archive of each target, the last one in an %if, and the patches only read
    sources = (
        "%ifarch x86_64\nSource0: %{_sourcedir}/foo-x86.tar.gz\n%else\nSource0: %{_sourcedir}/foo-1.0.tar.gz\n%endif\n"
    )
    read = "cat %{PATCH1000} | wc -l\ncat %{PATCH1001} | wc -l\n"
    text = (
        spec.read_text()
        .replace("BuildArch: noarch\n", sources)
        .replace("%install", f"%prep\n%autosetup -N\n{read}%install")
    )
    spec.write_text(text)
    # without parsing the spec to guess them
    args = ("patchset", str(repo), "--package", "foo", "--base", "v1.0")
    code, output = xcraft(*args)
    assert code == 1
    assert "the %prep of foo does not apply 0001-first-change.patch, 0002-second-change.patch for" in output
    assert spec.read_text() == text
    assert [p.name for p in spec.parent.iterdir()] == ["foo.spec"]
    # declared for all the targets, after the %if
    spec.write_text(text.replace("%autosetup -N", "%autosetup -p1"))
    code, output = xcraft(*args)
    assert code == 0, output
    assert "%endif\n# xcraft patchset: " in spec.read_text()
    # its parse, of a copy of the directory as updated, is not the one of the directory
    # like for guessing its base
    assert specs.parse(Project.find(), [root / "base/foo"])["foo"].source0.startswith("/project/base/foo/")
    assert sorted(p.name for p in spec.parent.iterdir()) == [
        "0001-first-change.patch",
        "0002-second-change.patch",
        "foo.spec",
    ]


@pytest.mark.usefixtures("me")
def should_list_the_patches_changed_since_the_fork_in_the_changelog(root: Path, repo: Path) -> None:
    write_spec(root, "foo")
    spec = root / "base/foo/foo.spec"
    released = "* Mon Dec 07 2026 test <test@example.com> - 1.0-1\n- First release\n"
    # with CRLF line endings, which rpm reads too
    spec.write_bytes(
        (spec.read_text().replace("%install", "%prep\n%autosetup -p1\n%install") + f"\n%changelog\n{released}")
        .replace("\n", "\r\n")
        .encode()
    )
    commit_base(root)
    # a patch of a file with CRLF line endings
    (repo / "dos").write_bytes(b"dos\r\n")
    git(repo, "add", "dos")
    git(repo, "commit", "-q", "--amend", "--no-edit")
    args = ("patchset", str(repo), "--package", "foo", "--base", "v1.0")
    # not in the entry of a release, without a bump
    code, output = xcraft(*args, "--no-bump")
    assert code == 0, output
    assert (
        "the patches are not listed in the changelog, whose latest entry is released: list them in a new one with "
        f"xcraft patchset {repo} --package foo, without --no-bump" in output
    )
    assert spec.read_text().endswith(f"%changelog\n{released}")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "patchset")
    # on a branch: exported again the same, nothing to list nor bump
    git(root, "checkout", "-qb", "feature")
    exported = spec.read_text()
    code, output = xcraft(*args)
    assert code == 0, output
    assert spec.read_text() == exported
    # the first change revised, the second one replaced
    git(repo, "reset", "-q", "--hard", "v1.0")
    (repo / "file").write_text("upstream\nfirst change, revised\n")
    git(repo, "commit", "-qam", "first change")
    commit(repo, "third change")
    code, output = xcraft(*args, "-m", "Update the patchset")
    assert code == 0, output
    assert "foo: patchset from v1.0, 1 added, 1 removed, 1 updated" in output
    assert "foo: 1.0-1 -> 1.0-2" in output
    entry = spec.read_text().split("%changelog\n")[1]
    assert entry.endswith(
        "- Update the patchset\n"
        "- Add new patches:\n  - 0002-third-change.patch\n"
        "- Removed patches:\n  - 0002-second-change.patch\n"
        "- Updated patches:\n  - 0001-first-change.patch\n"
        f"\n{released}"
    )
    assert re.search(r"^\* .* - 1\.0-2\n- Update the patchset\n", entry, re.MULTILINE)
    # those since the fork, not since the previous update; unless asked not to list them
    commit(repo, "fourth change")
    code, output = xcraft(*args, "--no-changelog")
    assert code == 0, output
    assert "Patch1002: 0003-fourth-change.patch" in spec.read_text()
    assert spec.read_text().split("%changelog\n")[1] == entry
    code, output = xcraft(*args)
    assert code == 0, output
    assert "- Add new patches:\n  - 0002-third-change.patch\n  - 0003-fourth-change.patch\n" in spec.read_text()
    # a commit inserted first numbers the others again: the first change as it was, only renamed, is not listed; the
    # second one, revised, is updated, by its subject
    git(repo, "reset", "-q", "--hard", "v1.0")
    (repo / "zero").write_text("zero\n")
    git(repo, "add", "zero")
    git(repo, "commit", "-qm", "zeroth change")
    commit(repo, "first change")
    (repo / "file").write_text("upstream\nfirst change\nsecond change, revised\n")
    git(repo, "commit", "-qam", "second change")
    code, output = xcraft(*args)
    assert code == 0, output
    assert (
        spec.read_text()
        .split("%changelog\n")[1]
        .endswith(
            "- Update the patchset\n"
            "- Add new patches:\n  - 0001-zeroth-change.patch\n"
            "- Updated patches:\n  - 0003-second-change.patch\n"
            f"\n{released}"
        )
    )


def should_keep_the_token_of_the_repository_out_of_the_spec(repo: Path, pkg: Path) -> None:
    git(repo, "remote", "add", "origin", "https://me:token@example.com/foo.git")
    update_patchset(pkg, pkg / "foo.spec", repo, "v1.0", 1000)
    assert f"{BEGIN}https://example.com/foo.git 1.0-xcpng" in (pkg / "foo.spec").read_text()


def should_guess_the_base_and_package_of_a_repository(repo: Path) -> None:
    git(repo, "remote", "add", "origin", "git@github.com:xcp-ng/foo.git")
    assert repo_name(repo) == "foo"
    assert guess_base(repo, "1.0") == "v1.0"
    with pytest.raises(PatchsetError, match="give the base of the patchset with --base"):
        guess_base(repo, "2.0")
    binary = Binary(name="foo-tools", evr="1.0-1", arch="noarch", provides=[], requires=[])
    packages = {"bar": Package(name="bar", binaries=[binary], source0="https://example.com/v1.0/foo-1.0.tar.gz")}
    assert guess_package("foo", packages) == "bar"
    assert guess_package("baz", packages) is None
