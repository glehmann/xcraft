"""The releases of the packages: xcraft bump, their versions, releases and changelogs."""

from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING

import pytest

from tests import ARCH, config, copy_project, git
from xcraft.packaging import release
from xcraft.packaging.release import (
    add_changelog_entry,
    bump_release,
    reset_release,
    same_version,
    set_version,
    sub_release,
    update_specs,
)
from xcraft.packaging.sources import archive_name, read_manifest, write_manifest
from xcraft.project import Project

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("release", "bumped"),
    [
        ("1%{?xsrel}.3%{?dist}", "1%{?xsrel}.4%{?dist}"),
        ("5%{?dist}", "6%{?dist}"),
        ("0.ydi.25%{?dist}", "0.ydi.26%{?dist}"),
        ("9", "10"),
        ("2.219ab5b%{?autorev}", "3.219ab5b%{?autorev}"),
    ],
)
def should_bump_the_last_number_of_the_release(release: str, bumped: str) -> None:
    spec = f"Name: foo\nRelease:  {release}\n%package devel\nRelease: 1\n"
    assert bump_release(spec) == f"Name: foo\nRelease:  {bumped}\n%package devel\nRelease: 1\n"


def should_refuse_to_bump_a_release_without_number() -> None:
    with pytest.raises(ValueError, match=re.escape("no number to bump in Release: %{_release}%{dist}")):
        bump_release("Release: %{_release}%{dist}\n")


def should_put_the_release_of_a_preview_under_master_s_by_a_number_at_its_end() -> None:
    # at the end, past a hash too, for rpm to order it between master's and master's next
    assert sub_release("Release: 2.219ab5b%{?autorev}%{?dist}\n") == "Release: 2.219ab5b.1%{?autorev}%{?dist}\n"
    assert bump_release("Release: 2.219ab5b.1%{?dist}\n") == "Release: 2.219ab5b.2%{?dist}\n"


def should_add_the_changelog_entry_first() -> None:
    spec = "Name: foo\n%changelog\n* Mon Jan 05 2026 Someone <s@example.com> - 1.0-1\n- Initial\n"
    entry = {"evr": "1.0-2", "author": "Me <me@example.com>", "message": "Fix it", "day": date(2026, 10, 19)}
    assert add_changelog_entry(spec, **entry) == (
        "Name: foo\n%changelog\n* Mon Oct 19 2026 Me <me@example.com> - 1.0-2\n- Fix it\n\n"
        "* Mon Jan 05 2026 Someone <s@example.com> - 1.0-1\n- Initial\n"
    )
    assert add_changelog_entry("Name: foo\n", **entry).endswith(
        "\n\n%changelog\n* Mon Oct 19 2026 Me <me@example.com> - 1.0-2\n- Fix it\n"
    )
    empty = add_changelog_entry(spec, evr="1.0-2", author="Me <me@example.com>", message="", day=date(2026, 10, 19))
    assert "- 1.0-2\n-\n\n* Mon Jan 05" in empty
    # at the end, without a newline
    assert add_changelog_entry("Name: foo\n%changelog", **entry) == (
        "Name: foo\n%changelog\n* Mon Oct 19 2026 Me <me@example.com> - 1.0-2\n- Fix it\n\n"
    )


def should_refuse_to_add_a_changelog_entry_to_an_autochangelog() -> None:
    with pytest.raises(ValueError, match="autochangelog"):
        add_changelog_entry(
            "%changelog\n%autochangelog\n",
            evr="1.0-2",
            author="Me <me@example.com>",
            message="",
            day=date(2026, 10, 19),
        )


@pytest.mark.parametrize(
    ("release", "reset"),
    [("1%{?xsrel}.3%{?dist}", "1%{?dist}"), ("1.0.ydi.2%{?dist}", "1%{?dist}"), ("5", "1"), ("%{rel}", "1%{rel}")],
)
def should_reset_the_release_to_1(release: str, reset: str) -> None:
    assert reset_release(f"Name: foo\nRelease: {release}\n") == f"Name: foo\nRelease: {reset}\n"


def should_set_the_version_or_the_macro_defining_it() -> None:
    assert set_version("Name: foo\nVersion:  1.0\n", "2.1") == "Name: foo\nVersion:  2.1\n"
    spec = "%global usver 6.12.0\nVersion: %{usver}\nSource0: linux-%{usver}.tar.xz\n"
    assert set_version(spec, "6.12.1") == "%global usver 6.12.1\nVersion: %{usver}\nSource0: linux-%{usver}.tar.xz\n"
    with pytest.raises(ValueError, match="made of macros"):
        set_version("Version: %{major}.%{minor}\n", "2.0")
    with pytest.raises(ValueError, match="must be defined once"):
        set_version("Version: %{usver}\n", "2.0")


def should_name_the_archive_after_its_url() -> None:
    assert archive_name("https://ftp.gnu.org/gnu/grub/grub-2.12.tar.xz") == "grub-2.12.tar.xz"
    assert archive_name("https://github.com/x/y/archive/v1.0.tar.gz#/y-1.0.tar.gz") == "y-1.0.tar.gz"


def should_group_the_packages_of_the_same_version() -> None:
    groups = [["kernel", "kernel-headers"]]
    assert same_version(groups, "kernel-headers") == ["kernel", "kernel-headers"]
    assert same_version(groups, "xen") == ["xen"]


def _project(tmp_path: Path, build_environment: Path, specs: dict[str, str]) -> Project:
    """Return a project with the `specs`, by package."""
    root = tmp_path / "project"
    copy_project(root, build_environment)
    for name, spec in specs.items():
        (root / "base" / name).mkdir()
        (root / "base" / name / f"{name}.spec").write_text(spec)
    return Project(root, config()).on_host()


def _on_two_platforms(project: Project) -> Project:
    """Return `project` building for its platform and for another architecture."""
    project.config.platforms = [
        project.platform,
        "linux/amd64" if project.platform == "linux/arm64" else "linux/arm64",
    ]
    return project


def _bump(project: Project, names: list[str], version: str = "") -> None:
    update_specs(project, project.parsed, names, version=version, author="Me", message="", day=date(2026, 10, 19))


def _spec(name: str, lines: str, release: str = "Release: 1%{?dist}\n") -> str:
    return (
        f"Name: {name}\nVersion: 1\n{release}Summary: {name}\nLicense: MIT\n{lines}"
        f"%description\n{name}\n%files\n/{name}\n%changelog\n"
    )


def should_refuse_a_bump_which_does_not_increase_the_release(tmp_path: Path, build_environment: Path) -> None:
    untaken = "%if 0\nRelease: 1%{?dist}\n%else\nRelease: 7%{?dist}\n%endif\n"
    # built on this platform, or on the other one only
    for case, lines in enumerate(("", f"ExcludeArch: {ARCH.removesuffix('_v2')}\n")):
        spec = _spec("a", lines, untaken)
        project = _on_two_platforms(_project(tmp_path / str(case), build_environment, {"a": spec}))
        with pytest.raises(
            ValueError, match="a: the version and release of its binaries did not increase: a, 1-7 then 1-7"
        ):
            _bump(project, ["a"])
        assert (project.root / "base/a/a.spec").read_text() == spec


def should_keep_the_archives_a_new_version_still_uses(tmp_path: Path, build_environment: Path) -> None:
    for name in ("a-1.tar.gz", "a-2.tar.gz", "b-1.tar.gz", "b-2.tar.gz"):
        (tmp_path / name).write_text(name)
    source = f"Source0: file://{tmp_path}/%{{name}}-%{{version}}.tar.gz\n"
    project = _project(
        tmp_path, build_environment, {"a": _spec("a", f"{source}Source1: a-1.tar.gz\n"), "b": _spec("b", source)}
    )
    for name in ("a", "b"):
        write_manifest(project.root / "base" / name / "sources", {f"{name}-1.tar.gz": "a" * 64})
        _bump(project, [name], "2")
    assert read_manifest(project.root / "base/a/sources").keys() == {"a-1.tar.gz", "a-2.tar.gz"}
    assert read_manifest(project.root / "base/b/sources").keys() == {"b-2.tar.gz"}


def should_reset_the_release_on_a_new_version_only_when_all_the_binaries_advance(
    tmp_path: Path, build_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a-2.tar.gz").write_text("a")
    source = f"Source0: file://{tmp_path}/a-%{{version}}.tar.gz\n"
    lowered = '%if "%{version}" == "1"\nVersion: 9\n%else\nVersion: 8\n%endif'
    # on a preview whose latest entry is master's, under master's next release, like a plain bump
    preview = ("Version: 9", "%{?xsrel}.3.1", "p")
    cases = (("Version: %{version}", "1", ""), ("Version: 9", "%{?xsrel}.4", ""), (lowered, None, ""), preview)
    monkeypatch.setattr(release.branches, "in_official", lambda *_, **__: True)
    for case, (sub, bumped, line) in enumerate(cases):
        monkeypatch.setattr(release.branches, "preview", lambda *_, line=line: line or None)
        package = f"%package sub\nSummary: sub\n{sub}\n%description sub\nsub\n%files sub\n/sub\n"
        spec = _spec("a", f"%global xsrel 5\n{source}", "Release: %{?xsrel}.3%{?dist}\n").replace(
            "%changelog", f"{package}%changelog"
        )
        project = _project(tmp_path / str(case), build_environment, {"a": spec})
        if bumped is None:
            with pytest.raises(
                ValueError, match=r"a: the new version lowers the epoch and version of its binaries: a-sub, 9 then 8"
            ):
                _bump(project, ["a"], "2")
            assert (project.root / "base/a/a.spec").read_text() == spec
        else:
            _bump(project, ["a"], "2")
            assert f"Release: {bumped}%{{?dist}}" in (project.root / "base/a/a.spec").read_text()


def should_reset_the_release_whatever_the_binaries_of_the_platforms_the_package_is_excluded_on(
    tmp_path: Path, build_environment: Path
) -> None:
    (tmp_path / "a-2.tar.gz").write_text("a")
    arch = ARCH.removesuffix("_v2")
    # the subpackage keeps its version on the other platform only
    sub = f"%ifarch {arch}\nVersion: %{{version}}\n%else\nVersion: 9\n%endif\n"
    package = f"%package sub\nSummary: sub\n{sub}%description sub\nsub\n%files sub\n/sub\n"
    exclusive = f"ExclusiveArch: {arch}\n"
    # excluded there before and after, by one of the versions only, or built there
    by_version = '%if "%{{version}}" == "{}"\n' + exclusive + "%endif\n"
    cases = ((exclusive, "1"), (by_version.format(1), "1"), (by_version.format(2), "1"), ("", "4"))
    for case, (lines, bumped) in enumerate(cases):
        source = f"Source0: file://{tmp_path}/a-%{{version}}.tar.gz\n"
        spec = _spec("a", f"{source}{lines}", "Release: 3%{?dist}\n").replace("%changelog", f"{package}%changelog")
        project = _on_two_platforms(_project(tmp_path / str(case), build_environment, {"a": spec}))
        _bump(project, ["a"], "2")
        assert f"Release: {bumped}%{{?dist}}" in (project.root / "base/a/a.spec").read_text()


def should_bump_the_file_of_a_linked_spec(tmp_path: Path, build_environment: Path) -> None:
    project = _project(tmp_path, build_environment, {"a": _spec("a", "")})
    link = project.root / "base/a/a.spec"
    link.rename(file := project.root / "shared.spec")
    link.symlink_to("../../shared.spec")  # as the container of the specs resolves it
    with pytest.raises(ValueError, match="the Source0 of a is not a URL"):
        _bump(project, ["a"], "2")
    assert link.is_symlink()
    assert file.read_text() == _spec("a", "")
    _bump(project, ["a"])
    assert link.is_symlink()
    assert "Release: 2%{?dist}" in file.read_text()


def should_extend_the_release_of_upstream_on_the_first_bump_after_an_import(
    tmp_path: Path, build_environment: Path
) -> None:
    # like 3.5.1 after upstream's 3.5, rather than 3.6, which upstream would take next
    project = _project(tmp_path, build_environment, {"a": _spec("a", "")})
    root, spec = project.root, project.root / "base/a/a.spec"
    git(root, "init", "-q", "-b", "master")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    git(root, "checkout", "-qb", "import/a/master")
    spec.write_text(_spec("a", "", "Release: 3.5%{?dist}\n"))
    git(root, "commit", "-qam", "Update\n\nImported-from: xcp-ng-rpms/a@0123456789abcdef")
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--no-ff", "-m", "Merge a", "import/a/master")
    _bump(project, ["a"])
    assert "Release: 3.5.1%{?dist}" in spec.read_text()
    # then like any of ours
    _bump(project, ["a"])
    assert "Release: 3.5.2%{?dist}" in spec.read_text()


def should_put_a_preview_under_the_extended_release_of_master(
    tmp_path: Path, build_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # master's next would be 3.5.1, after upstream's 3.5: the preview's first, 3.5.0.1, is under it
    project = _project(tmp_path, build_environment, {"a": _spec("a", "", "Release: 3.5%{?dist}\n")})
    spec = project.root / "base/a/a.spec"
    monkeypatch.setattr(release.branches, "in_official", lambda *_, **__: True)
    for upstream, bumped in (("3.5%{?dist}", "3.5.0.1%{?dist}"), ("3%{?dist}", "3.5.1%{?dist}")):
        monkeypatch.setattr(release, "upstream_release", lambda *_, upstream=upstream: upstream)
        assert f"Release: {bumped}" in release.bumped_text(project, spec, spec.read_text(), preview=True)


def should_change_nothing_when_a_bump_fails(tmp_path: Path, build_environment: Path) -> None:
    (tmp_path / "a-2.tar.gz").write_bytes(b"new")
    specs = {
        "a": f"Source0: file://{tmp_path}/a-%{{version}}.tar.gz\n",
        # no Source0, and rpm cannot parse it once bumped
        "b": '%if "%{release}" != "1%{?dist}"\n%{error:bad spec}\n%endif\n',
    }
    specs = {name: _spec(name, lines) for name, lines in specs.items()}
    project = _project(tmp_path, build_environment, specs)
    root = project.root
    # the archive of a downloaded, but b has none
    with pytest.raises(ValueError, match="the Source0 of b is not a URL"):
        _bump(project, ["a", "b"], "2")
    assert not (root / "base/a/sources").exists()
    assert {name: (root / "base" / name / f"{name}.spec").read_text() for name in specs} == specs
    with pytest.raises(RuntimeError, match=r"the specs cannot be parsed: b: .*bad spec"):
        _bump(project, ["a", "b"])
    assert {name: (root / "base" / name / f"{name}.spec").read_text() for name in specs} == specs
