"""The merges of the specs: their release and changelog, by xcraft resolve and the merge driver xcraft merge-spec."""

from __future__ import annotations

import re
import subprocess
from datetime import date
from typing import TYPE_CHECKING

import pytest

from tests import commit_base, git, jj_conflict, xcraft
from xcraft.packaging import release
from xcraft.packaging.release import merged_spec

if TYPE_CHECKING:
    from pathlib import Path

BASE = """\
Name: trivial
Version: 1.0
Release: 1%{?dist}
Summary: Trivial

%build
echo build

%files
/usr/share/trivial

%changelog
* Mon Jul 10 2026 Test User <test@example.com> - 1.0-1
- Initial package
"""


def bumped(spec: str, entry: str, *, release: str = "2", version: str = "") -> str:
    """Return `spec` with its Release, and maybe its Version, changed, and the changelog `entry` first."""
    spec = re.sub(r"^Release: \S+?%", f"Release: {release}%", spec, flags=re.MULTILINE)
    spec = spec.replace("Version: 1.0\n", f"Version: {version}\n") if version else spec
    return spec.replace("%changelog\n", f"%changelog\n{entry}\n")


MASTER = "* Tue Dec 01 2026 Master <m@example.com> - 1.0-2\n- Fix on master\n"
FEATURE = "* Mon Nov 30 2026 Dev <d@example.com> - 1.0-2\n- Add the feature\n"


def should_move_the_bump_of_a_branch_above_its_official_line() -> None:
    official = bumped(BASE, MASTER).replace("%build\n", "%build\nexport X=1\n")
    branch = bumped(BASE, FEATURE).replace("%files\n", "%files\n%doc README\n")
    text, conflicted = merged_spec(BASE, official, branch, theirs_official=False, day=date(2026, 12, 11))
    assert not conflicted
    # the release after master's, and the entry of the branch of that release, of the day of the merge, first
    assert "Release: 3%{?dist}\n" in text
    assert text.split("%changelog\n")[1] == (
        "* Fri Dec 11 2026 Dev <d@example.com> - 1.0-3\n- Add the feature\n\n"
        f"{MASTER}\n"
        "* Mon Jul 10 2026 Test User <test@example.com> - 1.0-1\n- Initial package\n"
    )
    # the other changes of both
    assert "%build\nexport X=1\necho build\n" in text
    assert "%files\n%doc README\n" in text


def should_take_the_spec_of_the_official_line_once_it_landed_the_changes_of_the_branch() -> None:
    # the feature of a preview, landed on master by commits of its own, after a fix of master: another day and release
    landed = "* Wed Dec 09 2026 Dev <d@example.com> - 1.0-3\n- Add the feature\n"
    official = bumped(bumped(BASE, MASTER), landed, release="3")
    # master merged into the preview
    text, conflicted = merged_spec(BASE, bumped(BASE, FEATURE), official, theirs_official=True, day=date(2026, 12, 11))
    assert not conflicted
    assert text == official


def should_keep_both_entries_of_the_same_author_and_day() -> None:
    entry = "* Tue Dec 01 2026 Master <m@example.com> - 1.0-2\n- {}\n"
    official, branch = (bumped(BASE, entry.format(message)) for message in ("Fix on master", "Add the feature"))
    text, conflicted = merged_spec(BASE, official, branch, theirs_official=False, day=date(2026, 12, 11))
    assert not conflicted
    assert text.split("%changelog\n")[1].startswith(
        "* Fri Dec 11 2026 Master <m@example.com> - 1.0-3\n- Add the feature\n\n"
        "* Tue Dec 01 2026 Master <m@example.com> - 1.0-2\n- Fix on master\n"
    )


def should_move_the_bump_of_a_branch_above_when_the_older_entries_name_no_version() -> None:
    base = BASE.replace("<test@example.com> - 1.0-1\n", "<test@example.com>\n")
    official, branch = (bumped(base, entry) for entry in (MASTER, FEATURE))
    text, conflicted = merged_spec(base, official, branch, theirs_official=False, day=date(2026, 12, 11))
    assert not conflicted
    assert "Release: 3%{?dist}\n" in text
    assert text.split("%changelog\n")[1].startswith("* Fri Dec 11 2026 Dev <d@example.com> - 1.0-3\n")


@pytest.mark.parametrize("field", ["Version", "macro"])
def should_keep_the_release_of_a_branch_updating_the_version(field: str) -> None:
    # the version in a macro, which xcraft bump --version updates, rather than in Version
    base = BASE.replace("Version: 1.0\n", "%global upstream 1.0\nVersion: %{upstream}\n") if field == "macro" else BASE
    entry = "* Mon Nov 30 2026 Dev <d@example.com> - 2.0-1\n- Update to 2.0\n"
    branch = bumped(
        base.replace("upstream 1.0", "upstream 2.0"), entry, release="1", version="" if field == "macro" else "2.0"
    )
    text, conflicted = merged_spec(base, bumped(base, MASTER), branch, theirs_official=False, day=date(2026, 12, 11))
    assert not conflicted
    assert (
        "upstream 2.0\nVersion: %{upstream}\n" if field == "macro" else "Version: 2.0\n"
    ) + "Release: 1%{?dist}\n" in text
    # by date
    assert text.split("%changelog\n")[1].startswith(f"{MASTER}\n* Mon Nov 30 2026 Dev <d@example.com> - 2.0-1\n")


@pytest.mark.parametrize("ours", ["official", "branch"])
def should_leave_the_other_conflicts_marked_ours_first(ours: str) -> None:
    theirs_official = ours == "branch"
    official = bumped(BASE, MASTER).replace("echo build", "echo master")
    branch = bumped(BASE, FEATURE).replace("echo build", "echo feature")
    sides = [("official", "echo master"), ("branch", "echo feature")][:: -1 if theirs_official else 1]
    ours, theirs = (official, branch)[:: -1 if theirs_official else 1]
    text, conflicted = merged_spec(BASE, ours, theirs, theirs_official=theirs_official, day=date(2026, 12, 11))
    assert conflicted
    (left, left_line), (right, right_line) = sides
    assert f"<<<<<<< {left}\n{left_line}\n||||||| base\necho build\n=======\n{right_line}\n>>>>>>> {right}\n" in text
    assert "Release: 3%{?dist}\n" in text


def should_leave_the_release_marked_when_both_change_it_without_entries() -> None:
    official, branch = (re.sub(r"^Release: 1", f"Release: {n}", BASE, flags=re.MULTILINE) for n in (2, 3))
    text, conflicted = merged_spec(BASE, official, branch, theirs_official=False, day=date(2026, 12, 11))
    assert conflicted
    assert "<<<<<<< official\nRelease: 2%{?dist}\n||||||| base\nRelease: 1%{?dist}\n=======\nRelease: 3" in text


@pytest.mark.parametrize("removed_by", ["official", "branch"])
def should_leave_an_entry_marked_when_one_side_removes_it_and_the_other_changes_it(removed_by: str) -> None:
    base, noted = bumped(BASE, MASTER), MASTER.replace("- Fix on master\n", "- Fix on master, with notes\n")
    changed, removed = base.replace(MASTER, noted), base.replace(f"{MASTER}\n", "")
    official, branch = (removed, changed) if removed_by == "official" else (changed, removed)
    text, conflicted = merged_spec(base, official, branch, theirs_official=False, day=date(2026, 12, 11))
    assert conflicted
    # with the blank line after them
    ours, theirs = ("", f"{noted}\n") if removed_by == "official" else (f"{noted}\n", "")
    assert f"<<<<<<< official\n{ours}||||||| base\n{MASTER}\n=======\n{theirs}>>>>>>> branch\n" in text


_DIFF3 = re.compile(r"^<{7} [^\n]*\n(.*?)^\|{7} [^\n]*\n(.*?)^={7}\n(.*?)^>{7} [^\n]*\n", re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("source", ["index", "markers", "jj"])
def should_resolve_master_merged_into_a_branch_bumping_the_same_package(root: Path, source: str) -> None:
    spec = root / "base/trivial/trivial.spec"
    commit_base(root)
    # of the same author and day: master's entry told apart by its message, which the feature's has, from an older
    # entry of master
    entry = "* Tue Dec 01 2026 Dev <d@example.com> - 1.0-2\n- {}\n"
    git(root, "checkout", "-qb", "feature")
    spec.write_text(bumped(spec.read_text(), entry.format("Initial package")).replace('"hello"', '"feature"'))
    git(root, "commit", "-qam", "feature")
    git(root, "checkout", "-q", "master")
    spec.write_text(bumped(spec.read_text(), entry.format("Fix on master")).replace('"hello"', '"master"'))
    git(root, "commit", "-qam", "fix")
    git(root, "checkout", "-q", "feature")
    # without their base in the file, for a merge in progress, whose index has it
    style = "merge" if source == "index" else "diff3"
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "-c", f"merge.conflictStyle={style}", "merge", "-q", "master")
    if source != "index":  # in the file only, like those of jj
        git(root, "add", "base/trivial/trivial.spec")
    # the conflict of %build resolved by hand, kept
    hunk = re.compile(r'^<<<<<<< [^\n]*\necho "feature".*?^>>>>>>> [^\n]*\n', re.MULTILINE | re.DOTALL)
    spec.write_text(hunk.sub('echo "by hand" > hello.txt\n', spec.read_text(), count=1))
    if source == "jj":  # as jj marks them by default: a side as a diff from the base
        spec.write_text(_DIFF3.sub(lambda m: jj_conflict(m[2], m[1], m[3]), spec.read_text()))
        assert "%%%%%%%" in spec.read_text()
    code, output = xcraft("resolve")
    assert code == 0, output
    assert "trivial: resolved" in output
    # the side of master, the official one, whichever git names ours
    assert "Release: 3%{?dist}\n" in spec.read_text()
    assert re.search(
        r"^%changelog\n\* \w+ \w+ \d+ \d+ Dev <d@example\.com> - 1\.0-3\n- Initial package\n\n"
        r"\* Tue Dec 01 2026 Dev <d@example\.com> - 1\.0-2\n- Fix on master\n",
        spec.read_text(),
        re.MULTILINE,
    )
    assert 'cd %{name}-%{version}\necho "by hand" > hello.txt\n\n%install' in spec.read_text()
    assert not git(root, "diff", "--name-only", "--diff-filter=U")


def should_leave_the_conflict_of_branches_merged_into_each_other_marked(root: Path) -> None:
    spec = root / "base/trivial/trivial.spec"
    commit_base(root)
    text = spec.read_text()

    def commit(says: str) -> None:
        spec.write_text(text.replace('"hello"', f'"{says}"'))
        git(root, "commit", "-qam", says)

    git(root, "checkout", "-qb", "feature")
    commit("feature")
    git(root, "checkout", "-q", "master")
    commit("master")
    # each merged into the other, resolved otherwise: git merges their two merge bases first, whose conflict it nests
    # in the base of this one, with longer markers
    for branch, other in (("master", "feature"), ("feature", "master~")):
        git(root, "checkout", "-q", branch)
        with pytest.raises(subprocess.CalledProcessError):
            git(root, "merge", "-q", other)
        commit(f"{branch} again")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "-c", "merge.conflictStyle=diff3", "merge", "-q", "master")
    assert "<<<<<<<<<" in spec.read_text()
    code, output = xcraft("resolve")
    assert code == 1, output
    assert "unresolved conflicts in base/trivial/trivial.spec" in output
    # one conflict, of the two sides, and nothing of it out of its markers
    left = re.findall(r"^<{7} .*?^>{7} .*?\n", spec.read_text(), re.MULTILINE | re.DOTALL)
    assert len(left) == 1
    assert spec.read_text().replace(left[0], 'echo "hello" > hello.txt\n') == text
    ours, theirs = re.split(r"^\|{7} .*?^={7}\n", left[0], flags=re.MULTILINE | re.DOTALL)
    assert 'echo "feature again"' in ours
    assert 'echo "master again"' in theirs


@pytest.mark.usefixtures("me")
def should_merge_the_specs_with_the_driver_xcraft_configures(root: Path) -> None:
    (root / ".gitattributes").write_text("*.spec merge=xcraft\n")
    spec = root / "base/trivial/trivial.spec"
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    assert xcraft("bump", "trivial", "-m", "Add the feature")[0] == 0  # configuring the driver, as any build
    git(root, "commit", "-qam", "feature")
    git(root, "checkout", "-q", "master")
    spec.write_text(bumped(spec.read_text(), MASTER))
    # the entry of the feature in another spec of master, which does not make the feature official
    other = root / "base/with-deps/with-deps.spec"
    other.write_text(
        other.read_text() + f"\n{release.latest_entry(git(root, 'show', f'feature:{spec.relative_to(root)}'))}\n"
    )
    git(root, "commit", "-qam", "fix")
    # merged without conflict, the branch above master
    git(root, "checkout", "-q", "feature")
    git(root, "merge", "-q", "master", "-m", "merge")
    assert "Release: 3%{?dist}\n" in spec.read_text()
    assert re.search(
        r"^%changelog\n\* .* Me <me@example\.com> - 1\.0-3\n- Add the feature\n\n\* Tue Dec 01",
        spec.read_text(),
        re.MULTILINE,
    )


@pytest.mark.usefixtures("me")
def should_merge_master_into_a_preview_under_its_releases(root: Path) -> None:
    (root / ".gitattributes").write_text("*.spec merge=xcraft\n")
    spec = root / "base/trivial/trivial.spec"
    commit_base(root)
    git(root, "checkout", "-qb", "preview/qcow2")
    config = root / "xcraft.toml"
    config.write_text(f'preview = "qcow2"\n{config.read_text()}')
    assert xcraft("bump", "trivial", "-m", "Add it")[0] == 0  # configuring the driver, as any build
    git(root, "commit", "-qam", "qcow2")
    git(root, "checkout", "-qb", "feature")
    assert xcraft("bump", "trivial", "-m", "Fix it")[0] == 0
    git(root, "commit", "-qam", "fix")
    git(root, "checkout", "-q", "master")
    spec.write_text(bumped(spec.read_text(), MASTER))
    git(root, "commit", "-qam", "master")
    # master merged into the preview: the entry of the preview above master's, under its release
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "master", "-m", "merge")
    assert "Release: 2.1%{?dist}\n" in spec.read_text()
    added = r"\* .* Me <me@example\.com> - 1\.0-2\.1\n- Add it\n"
    assert re.search(rf"^%changelog\n{added}\n\* Tue Dec 01 2026 Master", spec.read_text(), re.MULTILINE)
    # the preview merged into a branch of it, the official side: the entry of the branch above the preview's
    git(root, "checkout", "-q", "feature")
    git(root, "merge", "-q", "preview/qcow2", "-m", "merge")
    assert "Release: 2.2%{?dist}\n" in spec.read_text()
    fixed = r"\* .* Me <me@example\.com> - 1\.0-2\.2\n- Fix it\n"
    assert re.search(rf"^%changelog\n{fixed}\n{added}\n\* Tue Dec 01 2026 Master", spec.read_text(), re.MULTILINE)
