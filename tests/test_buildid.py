"""Build IDs: the numbers of the builds, in xcraft.builds, and the development builds."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from tests import (
    ARCH,
    TOML,
    commit_base,
    config,
    edit,
    git,
    locked,
    needs_toyrun,
    ours,
    streams,
    undeclare,
    update,
    write_spec,
    xcraft,
)
from xcraft import branches
from xcraft.buildenv import container, resolution
from xcraft.buildenv.buildlock import BuildId, builds_path, drop_gone, load_builds, parse_builds, save_builds
from xcraft.buildenv.graph import components
from xcraft.buildenv.lock import Lock, load_lock, save_lock
from xcraft.builds import buildid, buildkey, checks, devbuilds, scheduler
from xcraft.builds.cache import cache_keys, cached_build
from xcraft.distribution.iso import IsoRequest, checkout_iso, dev_suffixes, iso_key, iso_name
from xcraft.project import Project

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from xcraft.buildenv.resolution import Resolved


def should_give_the_same_build_ids_on_all_architectures(root: Path) -> None:
    # with-deps built against trivial on aarch64 only: %ifarch is noarch for noarch packages
    spec = root / "base/with-deps/with-deps.spec"
    text = spec.read_text().replace("BuildArch: noarch\n", "")
    spec.write_text(text.replace("BuildRequires: trivial\n", "%ifarch aarch64\nBuildRequires: trivial\n%endif\n"))
    projects = [Project.find(arch) for arch in ("x86_64_v2", "aarch64")]
    assert projects[0].deps["with-deps"] != projects[1].deps["with-deps"]
    assert (ids := buildid.compute(projects[0], None)) == buildid.compute(projects[1], None)
    # and the cache keys of their development builds, built against them on any architecture
    autorev = {"trivial": "~1.dev", "with-deps": "~1.dev"}
    assert cache_keys(projects[0], autorev, ids=ids) == cache_keys(projects[1], autorev, ids=ids)


def built_on_all_architectures() -> None:
    """Copy the builds of the host's architecture to the caches of the others, like CI builds them on each: those of
    the main branch, which reusing them needs on all.
    """
    project = Project.find()
    keys = cache_keys(project)
    for other in (p for p in project.all_platforms() if p.arch != project.arch):
        for name in project.packages:
            if (build := cached_build(project, name, keys[name])).exists():
                shutil.copytree(build, cached_build(other, name, keys[name]), dirs_exist_ok=True)


def _development_rpms() -> set[Path]:
    """Return the RPMs of the development builds of the cache, in <key>+b<n>~<c>.<id>/RPMS/<arch>/."""
    return {p for p in (Project.find().state / "cache/builds").rglob("*.rpm") if "~" in p.parents[2].name}


def built(*args: str) -> list[str]:
    """Build, and return the RPMs of the development builds made: those new in the cache."""
    before = _development_rpms()
    code, output = xcraft("build", *args)
    assert code == 0, output
    return sorted(p.name for p in _development_rpms() - before)


def should_keep_the_build_numbers_published_on_the_stable_stage(root: Path) -> None:
    commit_base(root)
    project = Project.find()
    builds = load_builds(project)
    trivial = builds.ids["trivial"]
    # published: a later build of trivial, of the same and another version, and a package removed since
    published = parse_builds(builds_path(project).read_text())
    published.ids["trivial"] = trivial.model_copy(update={"number": 3})
    published.history = {"trivial": {"0.9-1": "5"}, "gone": {"1:1.0-1": "2.1"}}
    save_builds(project, published)
    git(root, "commit", "-qam", "published")
    commit = git(root, "rev-parse", "HEAD")
    # kept: as they are, or higher, as rpm orders them, of an equal version
    git(root, "checkout", "-q", "-b", "kept")
    kept = parse_builds(builds_path(project).read_text())
    kept.ids["trivial"] = trivial.model_copy(update={"number": 4})
    kept.history = {"trivial": {"0.9-01": "5", trivial.evr or "": "3"}, "gone": {"1:1.0-1": "2.2"}}
    save_builds(project, kept)
    buildid.check_published_numbers(project, commit)
    # lost or lowered, of a package removed too
    git(root, "checkout", "-q", "-f", "master~1")
    with pytest.raises(
        buildid.BuildIdError,
        match=r"lose or lower numbers .*: gone 1:1\.0-1 \+b2\.1, trivial 0\.9-1 \+b5, trivial 1\.0-1 \+b3 \(\+b1\)\. ",
    ):
        buildid.check_published_numbers(project, commit)
    # unverifiable without the numbers it published
    with pytest.raises(buildid.BuildIdError, match=r"has no xcraft\.builds"):
        buildid.check_published_numbers(
            project, git(root, "commit-tree", "-m", "empty", "4b825dc642cb6eb9a060e54bf8d69288fbee4904")
        )


def should_check_no_restored_build_without_the_remote_storage(root: Path) -> None:
    commit_base(root, fetched=True)
    code, output = xcraft("reuse", "--check")
    assert code == 0, output
    assert "the main remote storage has the restored builds: none" in output


def should_reject_malformed_build_ids() -> None:
    key = "ab" * 32
    # keys of 64 hexadecimal digits only, which the release suffixes follow in the caches
    for invalid in ({"key": "abc"}, {"key": f"{key}0"}, {"accepts": key[1:]}):
        with pytest.raises(ValueError, match=r"key|accepts"):
            BuildId.model_validate({"number": 1, "key": key} | invalid)
    with pytest.raises(ValueError, match="number"):
        BuildId(number=0, key=key)  # the release suffix +b0, before the first build


def should_forget_the_build_ids_in_merge_conflicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "xcraft.toml").write_text(TOML)
    monkeypatch.setenv("XCRAFT_PROJECT", str(tmp_path))
    ids = {"bar": BuildId(number=1, key="ab" * 32), "foo": BuildId(number=2, key="cd" * 32)}
    path = builds_path(Project.find())
    save_builds(Project.find(), load_builds(Project.find()).model_copy(update={"ids": ids}))
    text = path.read_text()
    # a merge conflict of git, or of jj, which the build IDs given again resolve, keeping the other packages
    git_conflict = "<<<<<<< ours\nfoo.build = 2\n=======\nfoo.build = 3\n>>>>>>> theirs\n"
    jj_conflict = (
        "<<<<<<< conflict 1 of 1\n%%%%%%% diff\n-foo.build = 1\n+foo.build = 2\n+++++++ side\nfoo.build = 3\n"
        ">>>>>>> end\n"
    )
    for conflict in (git_conflict, jj_conflict):
        path.write_text(text.replace("foo.build = 2\n", conflict))
        assert buildid.read(Project.find()) == {"bar": ids["bar"]}
        drop_gone(project := Project.find())
        assert project.conflicted == {"foo"}
    # another command resolving it while this one is about to hold the project: its resolution kept
    path.write_text(text.replace("foo.build = 2\n", git_conflict))
    exclusive = Project.exclusive

    def resolved_first(self: Project) -> AbstractContextManager[None]:
        path.write_text(text.replace("foo.build = 2\n", "foo.build = 3\n"))
        return exclusive(self)

    monkeypatch.setattr(Project, "exclusive", resolved_first)
    drop_gone(project := Project.find())
    assert (buildid.read(project)["foo"].build, project.conflicted) == (3, set())


def should_number_the_builds_until_locked(root: Path) -> None:
    # the dist tag of a macro file, like the one a package of the project installs
    (root / "macros.dist").write_text("%xcpng_version 8.99\n%dist %{?autorev}.xcpng%{xcpng_version}")
    toml = f'macro_files = ["macros.dist"]\n{TOML.replace('dist = "%{?autorev}.xcpng8.99"\n', "")}'
    (root / "xcraft.toml").write_text(f'{toml}installer = ["bash"]\n')  # for the ISO
    code, output = xcraft("build")
    assert code == 0, output
    assert "updated the build IDs: trivial +b1, with-deps +b1" in output
    ids = buildid.read(Project.find())
    assert (
        f'\n# trivial\ntrivial.build = 1\ntrivial.key = "{ids["trivial"].key}"\n'
        in builds_path(Project.find()).read_text()
    )
    assert {p.name for p in root.glob(".xcraft/cache/builds/*/*/trivial/*/RPMS/*/*.rpm")} == {
        "trivial-1.0-1+b1.xcpng8.99.noarch.rpm"
    }
    # out of git, without the main branch to number against, a change keeps the numbers, with other keys
    edit(root, "changed")
    assert update() == {"trivial": 1, "with-deps": 1}
    assert all(i.key != ids[name].key for name, i in buildid.read(Project.find()).items())
    # those of a preview too, like in its source archive
    builds = load_builds(project := Project.find())
    first = builds.ids["trivial"]
    builds.ids["trivial"] = first.model_copy(update={"number": 0, "preview": "qcow2", "counter": 1})
    save_builds(project, builds)
    edit(root, "changed in the preview")
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    builds = load_builds(project := Project.find())
    assert builds.ids["trivial"].build == "0.0.qcow2.1"
    builds.ids["trivial"] = first
    save_builds(project, builds)
    # a merge conflict of xcraft.builds, which xcraft status says xcraft build --ids resolves
    path = builds_path(Project.find())
    path.write_text(
        path.read_text().replace(
            "trivial.build = 1\n", "<<<<<<< ours\ntrivial.build = 1\n=======\ntrivial.build = 2\n>>>>>>> theirs\n"
        )
    )
    code, output, errors = streams("status")
    assert code == 0, errors
    assert "numbered again for the merge conflicts of xcraft.builds, of trivial" in " ".join(errors.split())
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "resolved the merge conflicts of xcraft.builds: trivial numbered again\n" in output
    # checked by all the builds, of the ISOs too, of x86_64, whatever the host
    edit(root, "changed again")
    code, output = xcraft("build", "--locked")
    assert code == 1
    assert "--locked forbids it: trivial, with-deps" in output
    project = Project.find("x86_64_v2")
    project.frozen = True
    with pytest.raises(buildid.BuildIdError, match="--locked forbids it: trivial, with-deps"):
        checkout_iso(project, IsoRequest())


def should_change_nothing_with_xcraft_status_nor_dry_runs(root: Path) -> None:
    assert xcraft("build", "trivial")[0] == 0
    # bc, needed but not locked, which the lock gets by the next command changing the project
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("%description", "BuildRequires: bc\n%description", 1))
    files = {path: path.read_text() for path in (root / "xcraft.lock", root / "xcraft.builds")}
    with (root / ".xcraft/lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # held by another command, like a build
        code, shown = xcraft("status", "--full")
    assert code == 0, shown
    assert {path: path.read_text() for path in files} == files
    # nor the previews of a build and of a cleanup, though they know what it would change
    for command in (["build", "--dry-run"], ["clean", "--dry-run"]):
        code, output = xcraft(*command)
        assert code == 0, output
        assert {path: path.read_text() for path in files} == files
    code, output = xcraft("build", "--dry-run", "--locked")
    assert code == 1, output
    assert "upstream packages aren't locked, but --locked forbids locking them: bc" in " ".join(output.split())
    # nor with build IDs to change only
    changed = spec.read_text()
    spec.write_text(changed.replace("BuildRequires: bc\n", "").replace("Version: 1.0", "Version: 1.1"))
    assert xcraft("build", "--dry-run")[0] == 0
    assert {path: path.read_text() for path in files} == files
    code, output = xcraft("build", "--dry-run", "--locked")
    assert code == 1, output
    assert "the build IDs would change, but --locked forbids it" in " ".join(output.split())
    spec.write_text(changed)
    # but tells how to save them, the build IDs too, with the keys it gets then
    hinted = (
        "hint: xcraft build --ids saves the changes of xcraft.builds and xcraft.lock: the build numbers of trivial, "
        "with-deps\n"
    )
    assert shown.endswith(hinted)
    assert xcraft("build", "--ids")[0] == 0
    assert "bc" in load_lock(Project.find()).binaries[ARCH]
    assert xcraft("status", "--full") == (0, shown.removesuffix(hinted))


def should_show_the_inputs_of_the_build_keys(root: Path) -> None:
    update()
    code, output = xcraft("status", "trivial", "with-deps", "--inputs")
    assert code == 0, output
    shown = json.loads(output)
    for name in ("trivial", "with-deps"):
        # the key, as docs/build-keys.md specifies it: of its inputs and its name, that of its build ID
        inputs = json.dumps(shown[name]["inputs"], sort_keys=True)
        key = hashlib.sha256(f"{inputs}\0{name}".encode()).hexdigest()
        assert shown[name]["key"] == key
        assert shown[name]["build ID"] == buildid.read(Project.find())[name].text()
        assert shown[name]["build ID"].split()[1] == key
        # with the image of the machine the specs are parsed in, which the keys do not cover
        assert shown[name]["specs parsed in"].startswith("localhost/xcraft-build:")
    # with-deps is built against trivial: its inputs have its build ID
    package, recipe, lock, deps = shown["with-deps"]["inputs"]["with-deps"]
    assert deps == [["trivial", 1, shown["trivial"]["key"]]]
    assert recipe == shown["trivial"]["inputs"]["trivial"][1]
    assert sorted(lock) == ["aarch64", "x86_64_v2"]
    assert package != shown["trivial"]["inputs"]["trivial"][0]


def should_number_branches_against_the_main_branch(root: Path) -> None:
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    # the same number however many times the branch changes, to the package and those built against it
    edit(root, "feature", top=False)
    assert update() == {"trivial": 2, "with-deps": 2}
    key = buildid.read(Project.find())["trivial"].key
    edit(root, "feature again", top=False)
    assert update() == {"trivial": 2, "with-deps": 2}
    assert buildid.read(Project.find())["trivial"].key != key
    git(root, "commit", "-qam", "feature")
    # another branch merged first: 2 is taken
    git(root, "checkout", "-q", "master")
    edit(root, "master")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "master")
    git(root, "checkout", "-q", "feature")
    # not until merged: the branch is numbered against its fork only
    assert update() == {"trivial": 2, "with-deps": 2}
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-q", "master")
    assert "<<<<<<<" in (root / "xcraft.builds").read_text()
    assert update() == {"trivial": 3, "with-deps": 3}
    # back to the main branch's packages: its build IDs
    git(root, "checkout", "-q", "master", "--", "base")
    update()
    assert git(root, "diff", "master", "--", "xcraft.builds") == ""


def should_number_against_the_configured_main_branch(root: Path) -> None:
    (root / "xcraft.toml").write_text(f'main_branch = "main"\n{(root / "xcraft.toml").read_text()}')
    commit_base(root, "main")
    git(root, "checkout", "-qb", "feature")
    edit(root, "feature")
    assert update() == {"trivial": 2, "with-deps": 2}
    edit(root, "feature again")
    assert update() == {"trivial": 2, "with-deps": 2}


def start_maintenance(root: Path, at: str, name: str = "9.0", kind: str = "maint") -> None:
    """Start the maintenance branch maint/<name>, or the embargo branch of `kind` embargo, at `at`, and check it out."""
    code, output = xcraft("branch", kind, name, "--at", at)
    assert code == 0, output
    git(root, "checkout", "-q", f"{'embargo' if kind == 'embargo' else 'maint'}/{name}")


def version(name: str) -> str:
    """Return the version of the build of `name` xcraft status shows."""
    return next(line.split()[1] for line in xcraft("status", "--full")[1].splitlines() if line.split()[0] == name)


def should_number_maintenance_fixes_between_releases(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    release = git(root, "rev-parse", "HEAD")
    edit(root, "master", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qam", "master")
    # a fix of the release, on a maintenance branch: above the release's numbers, below master's next ones, told by
    # the maintenance branch its xcraft.toml declares
    start_maintenance(root, release)
    assert 'maintenance = "9.0"\n' in (root / "xcraft.toml").read_text()
    locked()
    git(root, "checkout", "-qb", "fix")
    edit(root, "fix")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    assert version("trivial") == "1.0-1+b1.1~1.dev.xcpng8.99"
    git(root, "commit", "-qam", "fix")
    git(root, "checkout", "-q", "maint/9.0")
    git(root, "merge", "-q", "--no-ff", "fix")
    # final builds there, checked as on master
    locked()
    assert version("trivial") == "1.0-1+b1.1.xcpng8.99"
    # the fix revised, on another branch of it
    git(root, "checkout", "-qb", "revised")
    edit(root, "revised")
    assert update() == {"trivial": "1.2", "with-deps": "1.2"}
    assert version("with-deps") == "1.0-1+b1.2~1.dev.xcpng8.99"
    git(root, "commit", "-qam", "revised")
    git(root, "checkout", "-q", "maint/9.0")
    git(root, "merge", "-q", "--no-ff", "revised")
    locked()
    # merged into master before its release: master's next numbers, which a release would let it adopt. The merge
    # brings the declaration of the maintenance branch, which master refuses
    git(root, "checkout", "-q", "master")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-q", "--no-ff", "maint/9.0")
    monkeypatch.setenv("GITHUB_BASE_REF", "master")
    with pytest.raises(buildid.BuildIdError, match=r'goes to master, but its xcraft\.toml keeps maintenance = "9.0"'):
        locked()
    # nor by naming another main branch: master is the main branch it has
    config = root / "xcraft.toml"
    config.write_text(f'main_branch = "next"\n{config.read_text()}')
    with pytest.raises(buildid.BuildIdError, match=r"goes to master, the main branch, but its xcraft\.toml names next"):
        locked()
    config.write_text(config.read_text().replace('main_branch = "next"\n', ""))
    undeclare(root)
    assert update() == {"trivial": 2, "with-deps": 3}
    assert version("trivial") == "1.0-1+b2~1.dev.xcpng8.99"
    git(root, "commit", "-qam", "merge")
    locked()
    monkeypatch.delenv("GITHUB_BASE_REF")
    # and the next one, after
    edit(root, "after the merge")
    assert update() == {"trivial": 3, "with-deps": 4}
    # the branch removed: the same
    git(root, "stash", "-q")
    git(root, "branch", "-qD", "maint/9.0")
    locked()


@pytest.mark.usefixtures("me")
def should_keep_the_builds_of_an_embargo_lifted(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    start_maintenance(root, git(root, "rev-parse", "HEAD"), "xsa-1", kind="embargo")
    edit(root, "fix")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "fix")
    config = root / "xcraft.toml"

    def lift(name: str = "xsa-1", extra: str = "") -> None:
        git(root, "checkout", "-q", "-B", f"maint/{name}", "embargo/xsa-1")
        config.write_text(config.read_text().replace('embargo = "xsa-1"', f'maintenance = "{name}"') + extra)
        git(root, "commit", "-qam", "Lift the embargo")
        monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", f"refs/heads/maint/{name}")

    # lifted: the declaration only, the same builds
    lift()
    locked()
    # with another build, which wasn't tested in private
    edit(root, "untested")
    update()
    git(root, "commit", "-q", "--amend", "-am", "Lift the embargo")
    with pytest.raises(
        buildid.BuildIdError, match=r"changes more .*: it changes base/trivial/trivial\.spec, xcraft\.b"
    ):
        locked()
    # or another setting
    lift(extra='[publish]\nrelease = "9.1"\n')
    with pytest.raises(buildid.BuildIdError, match=r"changes more .*: it changes other settings of xcraft\.toml\."):
        locked()
    # or another name, which would make it a public branch of its own
    lift("other")
    with pytest.raises(buildid.BuildIdError, match='declares embargo = "xsa-1": lifting an embargo keeps its name'):
        locked()


@pytest.mark.usefixtures("me")
def should_number_a_preview_after_the_builds_of_master_until_master_has_its_changes(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_base(root)
    # told by the preview its xcraft.toml declares, not by the name of the branch: pushed there, without it
    git(root, "checkout", "-qb", "preview/qcow2")
    monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/preview/qcow2")
    with pytest.raises(buildid.BuildIdError, match=r"goes to preview/qcow2, but its xcraft\.toml declares no line rat"):
        locked()
    monkeypatch.delenv("PRE_COMMIT_REMOTE_BRANCH")
    git(root, "checkout", "-q", "master")
    git(root, "branch", "-qD", "preview/qcow2")
    code, output = xcraft("branch", "preview", "qcow2")
    assert code == 0, output
    assert "created preview/qcow2" in output
    assert git(root, "log", "-1", "--format=%s", "preview/qcow2") == "Start the preview qcow2"
    assert "preview/qcow2 exists already" in xcraft("branch", "preview", "qcow2")[1]
    assert "isn't lowercase letters and numbers" in xcraft("branch", "preview", "QCow2")[1]
    # which rpm sorts like qcow2
    assert "without leading zeros" in xcraft("branch", "preview", "qcow02")[1]
    git(root, "checkout", "-q", "preview/qcow2")
    # a preview bumps its releases under master's: its build numbers tell its builds apart, after master's of the
    # same release, +b0 for a release master never built
    assert xcraft("bump", "trivial", "-m", "Add the feature")[1] == "trivial: 1.0-1 -> 1.0-1.1\n"
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "1.0.qcow2.1"}
    assert version("trivial") == "1.0-1.1+b0.0.qcow2.1~1.dev.xcpng8.99"
    git(root, "commit", "-qam", "qcow2")
    locked()
    assert version("trivial") == "1.0-1.1+b0.0.qcow2.1.xcpng8.99"
    # a branch of the preview: the next release under master's, its counter starting again, and the next counter of
    # the release of with-deps
    git(root, "checkout", "-qb", "feature")
    edit(root, "feature")
    assert xcraft("bump", "trivial", "-m", "Fix the feature")[1] == "trivial: 1.0-1.1 -> 1.0-1.2\n"
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "1.0.qcow2.2"}
    assert version("trivial") == "1.0-1.2+b0.0.qcow2.1~1.dev.xcpng8.99"
    git(root, "commit", "-qam", "feature")
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "--no-ff", "feature")
    locked()
    # master builds with-deps again: merged into the preview, its build is anchored on master's, and trivial, which
    # master did not change, keeps its build
    git(root, "checkout", "-q", "master")
    edit(root, "master", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qam", "master")
    git(root, "checkout", "-q", "preview/qcow2")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-q", "master")
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "2.0.qcow2.1"}
    git(root, "commit", "-qam", "merge master")
    locked()
    # never merged into master, whose builds would take the numbers of the preview
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--no-ff", "preview/qcow2")
    with pytest.raises(buildid.BuildIdError, match=r'goes to master, but its xcraft\.toml keeps preview = "qcow2"'):
        locked()
    git(root, "reset", "-q", "--hard", "HEAD^")
    # its changes land on master by a branch of their own: merged into the preview, they leave it master's builds
    git(root, "checkout", "-qb", "land")
    git(root, "checkout", "preview/qcow2", "--", "base/trivial")
    assert update() == {"trivial": 1, "with-deps": 3}
    git(root, "commit", "-qam", "land the feature")
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--no-ff", "land")
    locked()
    git(root, "checkout", "-q", "preview/qcow2")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-q", "master")
    assert update() == {"trivial": 1, "with-deps": 3}
    git(root, "commit", "-qam", "merge master")
    locked()


@pytest.mark.usefixtures("me")
def should_number_a_preview_after_the_builds_of_master_it_merged_below_the_current_commit(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_base(root)
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    git(root, "checkout", "-q", "preview/qcow2")
    xcraft("bump", "trivial", "-m", "Add the feature")
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "1.0.qcow2.1"}
    git(root, "commit", "-qam", "qcow2")
    git(root, "checkout", "-q", "master")
    edit(root, "master", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qam", "master")
    # a branch of the preview merging master, then changing trivial, which with-deps is built with: with-deps is
    # numbered after master's build, rather than after the preview's only, whose number master's would sort above
    git(root, "checkout", "-q", "-b", "feature", "preview/qcow2")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-q", "master")
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "2.0.qcow2.1"}
    git(root, "commit", "-qam", "merge master")
    edit(root, "feature")
    assert update() == {"trivial": "0.0.qcow2.2", "with-deps": "2.0.qcow2.1"}
    git(root, "commit", "-qam", "feature")
    # pushed as a branch of its own, for a pull request targeting the preview, which checks it then
    monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/feature")
    locked()
    monkeypatch.delenv("PRE_COMMIT_REMOTE_BRANCH")
    monkeypatch.setenv("GITHUB_BASE_REF", "preview/qcow2")
    locked()
    monkeypatch.delenv("GITHUB_BASE_REF")
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "--no-ff", "feature")
    locked()


@pytest.mark.usefixtures("me")
def should_refuse_a_preview_build_numbered_below_master_at_the_tip_of_the_preview(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_base(root)
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    git(root, "checkout", "-q", "preview/qcow2")
    xcraft("bump", "trivial", "-m", "Add the feature")
    update()
    git(root, "commit", "-qam", "qcow2")
    git(root, "checkout", "-q", "master")
    edit(root, "master", name="with-deps")
    update()
    git(root, "commit", "-qam", "master")
    # merged by a branch of the preview, its build of with-deps numbered after the release of master, not its build
    git(root, "checkout", "-q", "-b", "feature", "preview/qcow2")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-q", "master")
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "2.0.qcow2.1"}
    project = Project.find()
    builds = load_builds(project)
    builds.ids["with-deps"] = builds.ids["with-deps"].model_copy(update={"number": 0})
    save_builds(project, builds)
    git(root, "commit", "-qam", "merge master")
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "--no-ff", "feature")
    # at the tip of the preview, as CI checks a push, below the build of master it merged, which its version sorts
    # below
    monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
    monkeypatch.setenv("GITHUB_REF_NAME", "preview/qcow2")
    monkeypatch.setenv("XCRAFT_PREVIOUS", git(root, "rev-parse", "HEAD^"))
    with pytest.raises(buildid.BuildIdError):
        locked()
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "2.0.qcow2.1"}


@pytest.mark.usefixtures("me")
def should_keep_the_builds_master_restores_on_a_preview(root: Path) -> None:
    commit_base(root)
    good = git(root, "rev-parse", "HEAD")
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    before = buildid.read(Project.find())
    edit(root, "broken")
    edit(root, "broken", name="with-deps")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "broken")
    git(root, "revert", "--no-commit", "HEAD")
    # as xcraft reuse --from restores them, once the storage has them
    builds = load_builds(Project.find())
    builds.ids = {n: i.model_copy(update={"restored_from": good}) for n, i in before.items()}
    builds.history = {n: {i.evr or "": "2"} for n, i in before.items()}
    save_builds(Project.find(), builds)
    assert update() == {"trivial": 1, "with-deps": 1}
    git(root, "commit", "-qam", "restore")
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "--no-commit", "master")
    assert update() == {"trivial": 1, "with-deps": 1}
    git(root, "commit", "-qm", "merge master")
    locked()
    # above the highest of master once changed there
    xcraft("bump", "trivial", "-m", "Add the feature")
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "2.0.qcow2.1"}


def should_number_a_preview_after_the_build_of_master_reverting_a_change(root: Path) -> None:
    commit_base(root)
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    edit(root, "temporary", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qam", "change")
    git(root, "revert", "--no-commit", "HEAD")
    # the key of the first build again, under a number of its own, which hosts may have installed
    assert update() == {"trivial": 1, "with-deps": 3}
    git(root, "commit", "-qam", "Revert")
    git(root, "checkout", "-q", "preview/qcow2")
    # numbered before it is committed, like in a working copy of jj
    git(root, "merge", "-q", "--no-commit", "master")
    assert update() == {"trivial": 1, "with-deps": 3}
    git(root, "commit", "-qm", "merge master")
    locked()
    xcraft("bump", "trivial", "-m", "Add the feature")
    assert update() == {"trivial": "0.0.qcow2.1", "with-deps": "3.0.qcow2.1"}


@pytest.mark.usefixtures("me")
def should_keep_the_builds_of_master_bumping_a_release_on_a_preview_without_changes(root: Path) -> None:
    commit_base(root)
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    edit(root, "rebuild")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "rebuild")
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "master")
    locked()
    git(root, "checkout", "-q", "master")
    xcraft("bump", "trivial", "-m", "Change trivial")
    # numbered from 1 again, for its new release
    assert update() == {"trivial": 1, "with-deps": 3}
    git(root, "commit", "-qam", "bump")
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "--no-commit", "master")
    assert update() == {"trivial": 1, "with-deps": 3}


@pytest.mark.usefixtures("me")
def should_refuse_to_number_a_preview_without_the_main_branch(root: Path) -> None:
    commit_base(root)
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "branch", "-qD", "master")  # like a clone of the preview only
    code, output = xcraft("bump", "trivial", "-m", "Add the feature")
    assert code != 0, output
    assert "declares the preview qcow2, but master isn't fetched" in " ".join(output.split())
    with pytest.raises(branches.BranchError, match="declares the preview qcow2, but master isn't fetched"):
        update()


@pytest.mark.usefixtures("me")
def should_refuse_numbers_given_again_before_they_reach_their_branch(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_base(root)
    git(root, "checkout", "-qb", "preview/qcow2")
    config = root / "xcraft.toml"
    config.write_text(f'preview = "qcow2"\n{config.read_text()}')
    edit(root, "qcow2")
    update()
    git(root, "commit", "-qam", "qcow2")
    git(root, "update-ref", "refs/remotes/origin/preview/qcow2", "HEAD")  # pushed
    # a change of trivial given the number of the pushed build, like by a conflict resolved by keeping one side
    git(root, "checkout", "-qb", "feature")
    edit(root, "feature")
    update()
    project = Project.find()
    builds = load_builds(project)
    builds.ids["trivial"] = builds.ids["trivial"].model_copy(update={"counter": 1})
    save_builds(project, builds)
    git(root, "commit", "-qam", "feature")
    # numbered again on a branch going nowhere known; refused as given again when going to the preview, before the
    # push, or in a pull request targeting it, on the merge commit CI checks out
    with pytest.raises(buildid.LockedBuildIdError, match="build IDs would change, but --locked forbids it: trivial"):
        locked()
    monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/preview/qcow2")
    with pytest.raises(buildid.BuildIdError, match="the build IDs would change, but --locked forbids it: trivial"):
        locked()
    monkeypatch.delenv("PRE_COMMIT_REMOTE_BRANCH")
    git(root, "checkout", "-q", "--detach", "preview/qcow2")
    git(root, "merge", "-q", "--no-ff", "feature", "-m", "merge")
    monkeypatch.setenv("GITHUB_BASE_REF", "preview/qcow2")
    with pytest.raises(buildid.BuildIdError, match="the build IDs would change, but --locked forbids it: trivial"):
        locked()
    # and to master, which a preview never goes to
    monkeypatch.setenv("GITHUB_BASE_REF", "master")
    with pytest.raises(buildid.BuildIdError, match=r'goes to master, but its xcraft\.toml keeps preview = "qcow2"'):
        locked()


def should_number_the_branches_of_an_older_version_against_its_own_branch(root: Path) -> None:
    commit_base(root)
    # 9.0 forked from master, numbered against itself: its xcraft.toml names it, like the dist tags tell the versions
    # apart, and master's names it too, for a merge of 9.0 not to bring 9.0's
    config = root / "xcraft.toml"
    git(root, "checkout", "-qb", "9.0")
    config.write_text(f'main_branch = "9.0"\n{config.read_text()}')
    git(root, "commit", "-qam", "9.0")
    git(root, "checkout", "-q", "master")
    config.write_text(f'main_branch = "master"  # 9.1\n{config.read_text()}')
    edit(root, "9.1", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qam", "9.1")
    # its own numbers, whatever master's
    git(root, "checkout", "-q", "9.0")
    edit(root, "9.0")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "9.0 fix")
    locked()
    released = git(root, "rev-parse", "HEAD")
    edit(root, "9.0 after its release")
    assert update() == {"trivial": 3, "with-deps": 3}
    git(root, "commit", "-qam", "9.0 after its release")
    # its branches against it
    git(root, "checkout", "-qb", "feature")
    edit(root, "feature")
    assert update() == {"trivial": 4, "with-deps": 4}
    git(root, "checkout", "-q", "--", ".")
    # and a fix of its release, on a maintenance branch, after its numbers there
    start_maintenance(root, released)
    git(root, "checkout", "-qb", "hotfix")
    edit(root, "hotfix")
    assert update() == {"trivial": "2.1", "with-deps": "2.1"}


def should_identify_the_commit_of_the_checkout(root: Path) -> None:
    project = Project.find()
    assert branches.commit(project) is None  # out of git
    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root)
    head = git(root, "rev-parse", "HEAD")
    assert branches.commit(project) == head
    edit(root, "changed")
    assert branches.commit(project) == f"{head}-dirty"


@pytest.mark.skipif(not shutil.which("jj"), reason="needs jj")
def should_identify_the_commit_of_the_working_copy_of_jj(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the commit of its working copy, which git sees as changes, or its parent's while it is empty
    project = Project.find()
    (settings := tmp_path / "jj.toml").write_text('user.name = "test"\nuser.email = "test@example.com"\n')
    monkeypatch.setenv("JJ_CONFIG", str(settings))
    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root)
    head = git(root, "rev-parse", "HEAD")
    subprocess.run(["jj", "git", "init", "--colocate"], cwd=root, capture_output=True, check=True)
    assert branches.commit(project) == head
    edit(root, "changed with jj")
    working = branches.commit(project)
    assert working not in (head, f"{head}-dirty")
    log = ["jj", "log", "-r", "@", "--no-graph", "-T", "commit_id"]
    assert working == subprocess.run(log, cwd=root, capture_output=True, text=True, check=True).stdout


@pytest.mark.skipif(not shutil.which("jj"), reason="needs jj")
def should_find_the_commits_of_revisions_of_git_and_jj(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Project.find()
    (settings := tmp_path / "jj.toml").write_text('user.name = "test"\nuser.email = "test@example.com"\n')
    monkeypatch.setenv("JJ_CONFIG", str(settings))
    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root)
    head = git(root, "rev-parse", "HEAD")
    assert branches.revision_commit(project, "HEAD") == head
    assert branches.revision_commit(project, head[:12]) == head
    subprocess.run(["jj", "git", "init", "--colocate"], cwd=root, capture_output=True, check=True)
    log = ["jj", "log", "-r", "@-", "--no-graph", "-T", "change_id"]
    change = subprocess.run(log, cwd=root, capture_output=True, text=True, check=True).stdout
    assert branches.revision_commit(project, change) == head
    assert branches.revision_commit(project, "@-") == head
    # but none for revsets of several revisions, nor unknown ones
    assert branches.revision_commit(project, "all()") is None
    assert branches.revision_commit(project, "unknown") is None


@pytest.mark.skipif(not shutil.which("jj"), reason="needs jj")
def should_number_a_maintenance_branch_by_its_declaration_with_jj(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (settings := tmp_path / "jj.toml").write_text('user.name = "test"\nuser.email = "test@example.com"\n')
    monkeypatch.setenv("JJ_CONFIG", str(settings))

    def jj(*args: str) -> None:
        subprocess.run(["jj", *args], cwd=root, capture_output=True, check=True)

    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root)
    assert xcraft("branch", "maint", "xsa-123", "--at", "master")[0] == 0
    jj("git", "init", "--colocate")
    # a revision on the maintenance branch, whose declaration it has
    jj("new", "maint/xsa-123")
    edit(root, "fix")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    assert version("trivial") == "1.0-1+b1.1~1.dev.xcpng8.99"
    # one of master, whatever the bookmarks
    jj("bookmark", "create", "maint/other", "-r", "master")
    jj("new", "maint/other")
    edit(root, "fix")
    assert update() == {"trivial": 2, "with-deps": 2}


@pytest.mark.skipif(not shutil.which("jj"), reason="needs jj")
@pytest.mark.usefixtures("me")
def should_number_a_merge_of_jj_as_the_revisions_above_it(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (settings := tmp_path / "jj.toml").write_text('user.name = "test"\nuser.email = "test@example.com"\n')
    monkeypatch.setenv("JJ_CONFIG", str(settings))

    def jj(*args: str) -> None:
        subprocess.run(["jj", *args], cwd=root, capture_output=True, check=True)

    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root)
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    git(root, "checkout", "-q", "preview/qcow2")
    xcraft("bump", "trivial", "-m", "Add the feature")
    update()
    git(root, "commit", "-qam", "qcow2")
    git(root, "checkout", "-qb", "feature", "master")
    edit(root, "feature", name="with-deps")
    update()
    git(root, "commit", "-qam", "feature")
    jj("git", "init", "--colocate")
    # the preview merged into a branch of master, git seeing the first parent only, in both orders: numbered as the
    # empty revision above, where git sees the merge
    numbered = []
    for parents in (("feature", "preview/qcow2"), ("preview/qcow2", "feature")):
        jj("new", *parents)
        numbered.append(update())
        jj("new")
        assert update() == numbered[-1], parents
    assert numbered[0] == numbered[1] == {"trivial": "0.0.qcow2.1", "with-deps": "1.0.qcow2.2"}


def should_number_a_maintenance_branch_by_its_declaration_while_master_did_not_move(root: Path) -> None:
    commit_base(root)
    # named like one, but without its declaration: numbered as master's
    git(root, "checkout", "-qb", "maint/other")
    edit(root, "fix")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "checkout", "-q", "--", ".")
    # master still at the release: told a maintenance one by the declaration only
    git(root, "checkout", "-q", "master")
    start_maintenance(root, "master")
    git(root, "checkout", "-qb", "fix")
    edit(root, "fix")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    assert "--maintenance" in xcraft("build", "--ids", "--maintenance", "master")[1]  # no longer an option
    # its branch not fetched, its numbers unknown
    git(root, "branch", "-qD", "maint/9.0")
    with pytest.raises(branches.BranchError, match=r"maint/9\.0, the line of xcraft\.toml, isn't fetched"):
        update()


def should_refuse_maintenance_numbers_merged_by_fast_forward(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    start_maintenance(root, "master")
    git(root, "checkout", "-qb", "fix")
    edit(root, "fix")
    update()
    git(root, "commit", "-qam", "fix")
    git(root, "checkout", "-q", "maint/9.0")
    git(root, "merge", "-q", "--no-ff", "fix")
    # pushed to master from the maintenance branch, with its declaration
    monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/master")
    with pytest.raises(buildid.BuildIdError, match=r'goes to master, but its xcraft\.toml keeps maintenance = "9.0"'):
        locked()
    monkeypatch.delenv("PRE_COMMIT_REMOTE_BRANCH")
    # its commits on master's first-parent chain, with numbers master never gives, even without its declaration:
    # checked against master before the push, as CI does
    git(root, "checkout", "-q", "master")
    monkeypatch.setenv("XCRAFT_PREVIOUS", git(root, "rev-parse", "HEAD"))
    git(root, "merge", "-q", "--ff-only", "maint/9.0")
    undeclare(root)
    git(root, "commit", "-qam", "undeclare")
    with pytest.raises(
        buildid.BuildIdError, match="the build IDs would change, but --locked forbids it: trivial, with-deps"
    ):
        locked()


def should_skip_spec_tests_only_for_development_builds(root: Path) -> None:
    trivial, with_deps = (root / f"base/{n}/{n}.spec" for n in ("trivial", "with-deps"))
    trivial.write_text(trivial.read_text().replace("%files\n", "%check\necho trivial-checked\n\n%files\n"))
    assert xcraft("build")[0] == 0
    commit_base(root)
    shutil.rmtree(root / ".xcraft/cache/builds")
    git(root, "checkout", "-qb", "feature")
    with_deps.write_text(
        with_deps.read_text().replace("%files\n", "%check\necho with-deps-checked\nexit 1\n\n%files\n")
    )
    code, output = xcraft("build", "with-deps", "--nocheck")
    assert code == 0, output
    # the final build of trivial, which the remote storage misses, with its tests, unlike the development one
    (final,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*")
    assert "trivial-checked" in (final / "build.log").read_text()
    (development,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/with-deps/*")
    assert "~1.dev" in development.name
    assert "with-deps-checked" not in (development / "build.log").read_text()
    assert xcraft("build", "with-deps", "--nocheck") == (0, "2 cached\n")
    # as their previews say: made again without it only, and not ready until then
    assert xcraft("build", "with-deps", "--nocheck", "--dry-run") == (0, "0 to build, 2 cached\n")
    assert "1 to build" in xcraft("build", "with-deps", "--dry-run")[1]
    shown, counts = xcraft("status")[1].splitlines()
    assert (shown.split()[0], shown.split()[-1]) == ("with-deps", "unchecked")
    assert counts == "1 unchecked, 1 ready"
    # the builds with the tests make it again, which fails, keeping it for those without
    assert xcraft("build", "with-deps", "-n")[1].startswith("build    with-deps")
    code, output = xcraft("build", "with-deps")
    assert code == 1
    assert "✗ with-deps" in output, output
    assert xcraft("build", "with-deps", "--nocheck") == (0, "2 cached\n")


def should_refuse_development_build_options_that_conflict(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, output = xcraft("build", "--final", "--dev", "x")
    assert code == 2
    assert "--final and --dev cannot be used together" in output
    code, output = xcraft("build", "--nocheck", "--final")
    assert code == 2
    assert "final builds run the %check of the specs. Remove --nocheck." in " ".join(output.replace("│", "").split())
    monkeypatch.setenv("XCRAFT_DEV_COUNTER", "-1")
    code, output = xcraft("build", "--dev", "pr7")
    assert code != 0
    assert "$XCRAFT_DEV_COUNTER must be a positive number: -1" in output


@pytest.mark.parametrize(
    ("cycle", "alone"), [({"a": {"b"}, "b": {"a"}}, "a"), ({"a": {"b", "c"}, "b": {"a"}, "c": set()}, "c")]
)
def should_number_the_development_builds_of_a_cycle_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cycle: dict[str, set[str]], alone: str
) -> None:
    # a cycle of the dependencies of all the architectures, and maybe a package it is built against, all developed: new
    # on a branch
    (tmp_path / "xcraft.toml").write_text(TOML)
    git(tmp_path, "init", "-q", "-b", "master")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "checkout", "-qb", "feature")
    project = Project(tmp_path, config())
    project.config.platforms = [project.platform]  # the one of the dependencies given
    ours(project, monkeypatch, cycle)
    save_lock(project, Lock())
    hashes = dict.fromkeys(cycle, "1" * 64)

    def build(ident: str, names: list[str]) -> dict[str, str]:
        suffixes = devbuilds.dev_keys(project, ident, hashes)[1]
        devbuilds.keep_built(project, ident, suffixes, names, hashes)
        return suffixes

    assert build("dev", list(cycle)) == dict.fromkeys(cycle, "~1.dev")
    # another development build of a, or of c, which a is built against, alone: b, built against a, is not
    build("other", [alone])
    # but its next one, of other inputs, has a newer release, like a
    again = build("dev", list(cycle))
    assert again["b"] == again["a"] != "~1.dev"
    assert build("dev", list(cycle)) == again


def compression(root: Path, rpm: str) -> str:
    """Return the zstd level of the payload of the cached `rpm`, with T when compressed by several threads."""
    (path,) = root.glob(f".xcraft/cache/builds/*/*/*/*/RPMS/*/{rpm}")
    query = ["rpm", "-qp", "--qf", "%{PAYLOADFLAGS}", path]
    return subprocess.run(query, capture_output=True, text=True, check=True).stdout


@pytest.mark.skipif(not shutil.which("rpm"), reason="needs rpm")
def should_make_development_builds_of_the_changed_packages(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # a main branch with what the builds record in its lock, like those CI checks
    assert xcraft("build")[0] == 0
    commit_base(root)
    shutil.rmtree(root / ".xcraft/cache/builds")
    # on the main branch, final builds only
    assert built() == []
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed", name="with-deps")
    # only the changed package, trivial is the main branch's build
    assert built() == ["with-deps-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm"]
    # compressed faster than the final builds, which may be pushed
    assert compression(root, "with-deps-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm") == "3T"
    assert built() == []  # the same inputs: cached
    assert re.search(r"^with-deps +1\.0-1\+b2~1\.dev\.xcpng8\.99 +ready", xcraft("status", "--full")[1], re.MULTILINE)
    assert re.search(r"^trivial +1\.0-1\+b1\.xcpng8\.99 +ready", xcraft("status", "--full")[1], re.MULTILINE)
    edit(root, "changed again", name="with-deps")
    assert re.search(r"^with-deps +1\.0-1\+b2~2\.dev\.xcpng8\.99 +outdated", xcraft("status")[1], re.MULTILINE)
    assert built() == ["with-deps-1.0-1+b2~2.dev.xcpng8.99.noarch.rpm"]
    # another identifier: the counter goes on, for the builds to upgrade the previous ones
    assert built("--dev", "qcow2") == ["with-deps-1.0-1+b2~3.qcow2.xcpng8.99.noarch.rpm"]
    monkeypatch.setenv("XCRAFT_DEV", "qcow2")
    assert built() == []
    # final builds, even with $XCRAFT_DEV, but not with --dev
    assert built("--final") == []
    assert "with-deps-1.0-1+b2.xcpng8.99.noarch.rpm" in {
        p.name for p in root.glob(".xcraft/cache/builds/*/*/with-deps/*/RPMS/*/*.rpm")
    }
    assert compression(root, "with-deps-1.0-1+b2.xcpng8.99.noarch.rpm") == "19"
    # the repository of the development builds of the given packages, for test hosts
    code, output = xcraft("repo", "with-deps", "--baseurl", "http://example.com/qcow2/")
    assert code == 0, output
    repo = root / "repo-qcow2"
    assert sorted(p.name for p in repo.glob("*.rpm")) == ["with-deps-1.0-1+b2~3.qcow2.xcpng8.99.noarch.rpm"]
    assert "baseurl=http://example.com/qcow2/\n" in (repo / "xcraft-qcow2.repo").read_text()
    assert output.splitlines()[-2:] == [
        "on the hosts, with this directory at http://example.com/qcow2/:",
        "  copy xcraft-qcow2.repo to /etc/yum.repos.d/, then: dnf upgrade --refresh with-deps",
    ]
    # copied to a host, with the main branch's builds of the given packages too, which it may have in other builds:
    # by ssh and rsync doing nothing, without a host to copy to
    tools = root / "tools"
    tools.mkdir()
    for tool in ("ssh", "rsync"):
        (tools / tool).write_text(f'#!/bin/sh\necho "$@" >> {tools}/{tool}.log\n')
        (tools / tool).chmod(0o755)
    with monkeypatch.context() as patch:
        patch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        code, output, errors = streams("repo", "with-deps", "trivial", "--host", "h")
    assert code == 0, errors
    # the warnings on stderr, apart from the results on stdout
    assert "warning: no development builds of trivial; using the main branch's instead" in errors
    assert "warning" not in output
    assert sorted(p.name for p in repo.glob("*.rpm")) == [
        "trivial-1.0-1+b1.xcpng8.99.noarch.rpm",
        "with-deps-1.0-1+b2~3.qcow2.xcpng8.99.noarch.rpm",
    ]
    assert "repository on h, in /var/local/xcraft/qcow2" in output
    # with the key of its .repo file imported, for dnf not to ask, even with --assumeno
    assert (
        "rpm --import $(sed -n 's|^gpgkey=file://||p' /etc/yum.repos.d/xcraft-qcow2.repo)"
        in (tools / "ssh.log").read_text()
    )
    assert "dnf -y -q makecache --repo=xcraft-qcow2" in (tools / "ssh.log").read_text()
    # the development builds, as last built, are kept
    assert xcraft("clean")[0] == 0
    assert built() == []
    # what to install them with, rather than the paths of their RPMs
    edit(root, "changed once more", name="with-deps")
    code, output = xcraft("build")
    assert code == 0, output
    assert "hint: create a repository for test hosts with xcraft repo with-deps" in output
    assert ".rpm" not in output
    # numbered by CI, by the run number of a workflow, rather than the counters of .xcraft, which it does not keep
    edit(root, "changed in CI", name="with-deps")
    monkeypatch.setenv("XCRAFT_DEV_COUNTER", "42")
    assert built("--dev", "pr7") == ["with-deps-1.0-1+b2~42.pr7.xcpng8.99.noarch.rpm"]


def should_name_the_isos_after_the_development_builds_of_a_branch(root: Path) -> None:
    def key(dev: str | None) -> str:
        return iso_key(Project.find(), netinstall=False, volid=None, signer=None, dev=dev)

    # on the main branch, of final builds only, like the remote storage's
    commit_base(root)
    assert dev_suffixes(Project.find(), "dev") == {}
    assert key("dev") == key(None)
    # on another branch, of the development builds of the packages changed, like xcraft build makes them
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed", name="with-deps")
    assert dev_suffixes(Project.find(), "dev") == {"with-deps": "~1.dev"}
    assert len({key("dev"), key("other"), key(None)}) == 3
    name = iso_name(Project.find(), netinstall=False, signer=None, dev="dev")
    assert name.endswith(f".dev-{ARCH}.iso")
    assert name.removesuffix(f".dev-{ARCH}.iso") + f"-{ARCH}.iso" == iso_name(
        Project.find(), netinstall=False, signer=None
    )


def should_rebuild_dependents_against_other_development_builds(root: Path) -> None:
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed")
    edit(root, "changed", name="with-deps")
    assert built("--dev", "dev") == [
        "trivial-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm",
        "with-deps-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm",
    ]
    assert built("trivial", "--dev", "other") == ["trivial-1.0-1+b2~2.other.xcpng8.99.noarch.rpm"]
    # with-deps built again against another trivial: of a newer release, for the hosts to upgrade it
    assert built("--dev", "dev") == [
        "trivial-1.0-1+b2~3.dev.xcpng8.99.noarch.rpm",
        "with-deps-1.0-1+b2~2.dev.xcpng8.99.noarch.rpm",
    ]
    assert built("--dev", "dev") == []


def should_number_dependents_again_when_their_dependencies_change(root: Path) -> None:
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    # another release: what rpm generated for trivial, which with-deps is built against, changes with its build; the
    # builds of the new release are numbered from 1, those of with-deps, of the same one, from the next number
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("Release: 1%{?dist}", "Release: 2%{?dist}"))
    assert built() == [
        "trivial-1.0-2+b1~1.dev.xcpng8.99.noarch.rpm",
        "with-deps-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm",
    ]
    assert re.search(r"^with-deps +1\.0-1\+b2~1\.dev\.xcpng8\.99 +ready", xcraft("status", "--full")[1], re.MULTILINE)
    assert built() == []
    # without what the builds recorded: the cached builds record it again, before the keys of those built against them
    git(root, "checkout", "--", "xcraft.builds")
    assert xcraft("build", "--dry-run") == (0, "0 to build, 2 cached\n")
    assert built() == []
    # yet another release: from 1 again, for the counter too
    spec.write_text(spec.read_text().replace("Release: 2%{?dist}", "Release: 3%{?dist}"))
    assert built() == [
        "trivial-1.0-3+b1~1.dev.xcpng8.99.noarch.rpm",
        "with-deps-1.0-1+b2~2.dev.xcpng8.99.noarch.rpm",
    ]


def should_cache_builds_under_the_suffix_of_their_rpms(root: Path) -> None:
    # a dynamic BuildRequires the build environment has already, which the lock of the main branch misses: its build
    # records it, which changes its key, and its number
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("%prep", "%generate_buildrequires\necho coreutils\n\n%prep"))
    commit_base(root)
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    # cached under the release suffix of its RPMs, after its key
    (rpm,) = root.glob(".xcraft/cache/builds/*/*/trivial/*/RPMS/*/*.rpm")
    trivial = buildid.read(Project.find())["trivial"]
    assert trivial.build == 2
    assert (rpm.name, rpm.parents[2].name[64:]) == ("trivial-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm", "+b2~1.dev")


def should_refuse_numbers_given_again_on_the_main_branch(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    edit(root, "feature")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "feature")
    git(root, "checkout", "-q", "master")
    edit(root, "master")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "master")
    locked()
    # the branch merged, its conflict resolved by keeping its side: the numbers of the previous commit, for other keys,
    # which a push checks against the branch before it
    monkeypatch.setenv("XCRAFT_PREVIOUS", git(root, "rev-parse", "HEAD"))
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-q", "feature")
    git(root, "checkout", "-q", "--theirs", "--", ".")
    git(root, "commit", "-qam", "merged")
    with pytest.raises(
        buildid.BuildIdError, match="the build IDs would change, but --locked forbids it: trivial, with-deps"
    ):
        locked()
    # which xcraft status names, and the next update numbers after those of the previous commit, to commit: the push of
    # both is one update
    code, output = xcraft("status", "--local")
    assert code == 0, output
    assert output.endswith(
        "hint: xcraft build --ids saves the changes of xcraft.builds: the build numbers of trivial, with-deps\n"
    )
    assert update() == {"trivial": 3, "with-deps": 3}
    git(root, "commit", "-qam", "numbered again")
    locked()


def should_check_against_the_commit_built_before_when_given(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    base = git(root, "rev-parse", "HEAD").strip()
    git(root, "checkout", "-qb", "feature")
    edit(root, "first")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "first")
    first = git(root, "rev-parse", "HEAD").strip()
    edit(root, "second")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "second")
    locked()
    # both pushed at once on master: CI built none of the numbers of the first, and checks them from the branch before
    # the push; the tip of master has its own numbers, never replayed from its first parent
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--ff-only", "feature")
    locked()
    monkeypatch.setenv("XCRAFT_PREVIOUS", base)
    locked()
    # the first built
    monkeypatch.setenv("XCRAFT_PREVIOUS", first)
    with pytest.raises(
        buildid.BuildIdError, match="the build IDs would change, but --locked forbids it: trivial, with-deps"
    ):
        locked()
    # a new branch, whose previous commit is zeros, of the main one, which starts from no commit
    monkeypatch.setenv("XCRAFT_PREVIOUS", "0" * 40)
    with pytest.raises(branches.BranchError, match="master is a new branch, but the checkout has no commit its line"):
        locked()
    # one not fetched, which it can't be checked against
    monkeypatch.setenv("XCRAFT_PREVIOUS", "1" * 40)
    with pytest.raises(branches.BranchError, match="the branch before the push, isn't fetched"):
        locked()


def should_number_a_revert_after_the_reverted_builds(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def evrs() -> dict[str, str]:
        return {n: f"{i.evr}+b{i.build}" for n, i in buildid.read(Project.find()).items()}

    commit_base(root)
    edit(root, "change")
    update()
    git(root, "commit", "-qam", "change")
    # its old numbers back, below those of the reverted builds: the hosts would not upgrade to them, which a push checks
    monkeypatch.setenv("XCRAFT_PREVIOUS", git(root, "rev-parse", "HEAD"))
    git(root, "revert", "--no-edit", "HEAD")
    with pytest.raises(
        buildid.BuildIdError, match="the build IDs would change, but --locked forbids it: trivial, with-deps"
    ):
        locked()
    assert update() == {"trivial": 3, "with-deps": 3}
    git(root, "commit", "-qam", "numbered again")
    locked()
    monkeypatch.delenv("XCRAFT_PREVIOUS")
    # a release bump reverted: the package back to the older epoch-version-release resumes after its highest number,
    # which the history keeps without its key, and so do those built against it
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("Release: 1%", "Release: 2%"))
    update()
    git(root, "commit", "-qam", "release bump")
    assert evrs() == {"trivial": "1.0-2+b1", "with-deps": "1.0-1+b4"}
    monkeypatch.setenv("XCRAFT_PREVIOUS", git(root, "rev-parse", "HEAD"))
    git(root, "revert", "--no-edit", "HEAD")
    with pytest.raises(
        buildid.BuildIdError, match="the build IDs would change, but --locked forbids it: trivial, with-deps"
    ):
        locked()
    update()
    assert evrs() == {"trivial": "1.0-1+b4", "with-deps": "1.0-1+b5"}


def should_number_from_1_again_for_a_new_release(root: Path) -> None:
    commit_base(root)
    assert buildid.read(Project.find())["trivial"].evr == "1.0-1"
    # without the epoch-version-releases, like given before they were recorded: added, for the same numbers
    builds = root / "xcraft.builds"
    builds.write_text("".join(line for line in builds.read_text().splitlines(keepends=True) if ".evr = " not in line))
    git(root, "commit", "-qam", "without the EVRs")
    assert buildid.read(Project.find())["trivial"].evr is None
    assert update() == {"trivial": 1, "with-deps": 1}
    assert buildid.read(Project.find())["trivial"].evr == "1.0-1"
    git(root, "commit", "-qam", "with the EVRs")
    edit(root, "changed")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "changed")

    def release(number: int) -> None:
        spec = root / "base/trivial/trivial.spec"
        spec.write_text(re.sub(r"^Release: \d+", f"Release: {number}", spec.read_text(), flags=re.MULTILINE))

    # a greater release: from 1, which the name of its RPMs tells apart, but not for with-deps, built against it
    release(2)
    assert update() == {"trivial": 1, "with-deps": 3}
    assert buildid.read(Project.find())["trivial"].evr == "1.0-2"
    git(root, "commit", "-qam", "release 2")
    project = Project.find()
    project.frozen = True
    buildid.update(project)  # on the main branch, checked against the previous commit
    # back to a lower one, whose numbers were given before: after them
    release(1)
    assert update()["trivial"] == 3
    release(3)
    assert update()["trivial"] == 1


def set_spec(root: Path, field: str, value: str) -> None:
    """Set the `field` of the spec of trivial, like Release, to `value`."""
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(re.sub(rf"^{field}: \S+", f"{field}: {value}", spec.read_text(), flags=re.MULTILINE))


def numbered(name: str = "trivial") -> tuple[str, dict[str, str]]:
    """Return the epoch-version-release and build number of `name`, like 1.0-1+b2, and its history."""
    builds = load_builds(Project.find())
    i = builds.ids[name]
    return f"{i.evr}+b{i.build}", builds.history.get(name, {})


def should_resume_the_numbers_of_an_epoch_version_release_reverted_to(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_base(root)
    a = git(root, "rev-parse", "HEAD")
    for release in ("2", "3"):  # B and C, each of its own epoch-version-release
        set_spec(root, "Release", f"{release}%{{?dist}}")
        update()
        git(root, "commit", "-qam", f"release {release}")
    b, c = git(root, "rev-parse", "HEAD~"), git(root, "rev-parse", "HEAD")
    assert numbered() == ("1.0-3+b1", {"1.0-1": "1", "1.0-2": "1"})
    assert 'trivial.previous."1.0-1" = 1\n' in (root / "xcraft.builds").read_text()
    # one pull request reverting both: after the highest number of 1.0-1, never given again, whatever the history of
    # the branch, and however often numbered
    git(root, "checkout", "-qb", "revert")
    git(root, "revert", "--no-commit", c, b)
    update()
    assert numbered() == ("1.0-1+b2", {"1.0-2": "1", "1.0-3": "1"})
    reverted = (root / "xcraft.builds").read_text()
    update()
    assert (root / "xcraft.builds").read_text() == reverted
    git(root, "commit", "-qam", "Revert B and C")
    git(root, "checkout", "-qb", "stepwise", "master")
    git(root, "revert", "--no-commit", c)
    update()
    git(root, "commit", "-qam", "Revert C")
    git(root, "checkout", a, "--", "base/trivial")
    update()
    assert (root / "xcraft.builds").read_text() == reverted
    git(root, "commit", "-qam", "Revert B")
    # reverted cleanly by git, xcraft.builds back to that of A: refused
    monkeypatch.setenv("GITHUB_BASE_REF", "master")
    git(root, "checkout", "-q", "-b", "clean", "master")
    git(root, "revert", "--no-edit", c, b)
    with pytest.raises(buildid.LockedBuildIdError, match="build IDs would change, but --locked forbids it: trivial"):
        locked()
    # its history edited, the build IDs the same: refused, and written again by xcraft build --ids
    git(root, "checkout", "-q", "revert")
    locked()
    (root / "xcraft.builds").write_text(reverted.replace('trivial.previous."1.0-3" = 1\n', ""))
    git(root, "commit", "-q", "--amend", "-am", "Revert B and C")
    with pytest.raises(buildid.LockedBuildIdError, match=r"history of the build numbers would change, .*: trivial"):
        locked()
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "updated the build IDs: trivial history\n" in output
    assert (root / "xcraft.builds").read_text() == reverted
    monkeypatch.delenv("GITHUB_BASE_REF")
    # pushed to master with the commit in between, whose numbers CI never gave: one update from C
    git(root, "checkout", "-q", "-f", "master")
    git(root, "merge", "-q", "--ff-only", "stepwise")
    monkeypatch.setenv("XCRAFT_PREVIOUS", c)
    locked()
    monkeypatch.delenv("XCRAFT_PREVIOUS")
    # its tip, fetched, in a clean checkout: its own build IDs, rather than numbered again from the commit in between,
    # and their keys checked still
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    git(root, "checkout", "-q", "--detach", "master")
    code, output = xcraft("build", "--ids", "--locked")
    assert code == 0, output
    update()
    assert (root / "xcraft.builds").read_text() == reverted
    edit(root, "unreviewed")
    with pytest.raises(buildid.LockedBuildIdError, match="build IDs would change, but --locked forbids it: trivial"):
        locked()
    git(root, "checkout", "-q", "-f", "master")
    # B corrected: after its own build
    set_spec(root, "Release", "2%{?dist}")
    update()
    assert numbered()[0] == "1.0-2+b2"
    git(root, "commit", "-qam", "release 2 corrected")
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    # a pull request that doesn't have its target
    monkeypatch.setenv("GITHUB_BASE_REF", "master")
    git(root, "checkout", "-q", "revert")
    with pytest.raises(branches.BranchError, match="the checkout doesn't descend from master: merge it"):
        update()


def should_number_the_epoch_version_releases_rpm_compares_as_equal_together(root: Path) -> None:
    commit_base(root)
    edit(root, "change")
    update()
    git(root, "commit", "-qam", "change")
    set_spec(root, "Version", "2.0")
    update()
    git(root, "commit", "-qam", "2.0")
    assert numbered() == ("2.0-1+b1", {"1.0-1": "2"})
    # 1.00 is 1.0 for rpm
    set_spec(root, "Version", "1.00")
    update()
    assert numbered() == ("1.00-1+b3", {"2.0-1": "1"})


@pytest.mark.usefixtures("me")
def should_keep_the_numbers_of_a_package_removed_and_number_it_after_them_when_back(root: Path) -> None:
    write_spec(root, "added")
    commit_base(root)
    edit(root, "change", name="added")
    update()
    git(root, "commit", "-qam", "change")
    shutil.rmtree(root / "base/added")
    assert "added" not in update()
    assert load_builds(Project.find()).history["added"] == {"1.0-1": "2"}
    git(root, "commit", "-qam", "removed")
    locked()
    # back as it was: no key in the history, so after its last number, which hosts may have
    git(root, "checkout", "-q", "HEAD~", "--", "base/added")
    update()
    assert numbered("added") == ("1.0-1+b3", {})


def should_number_a_new_branch_pushed_from_the_commit_its_line_starts_from(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_base(root)
    start_maintenance(root, "master")
    git(root, "checkout", "-qb", "fix")
    for change in ("fix", "fix again"):
        edit(root, change)
        assert update() == {"trivial": "1.1", "with-deps": "1.1"}
        git(root, "commit", "-qam", change)
    git(root, "checkout", "-q", "maint/9.0")
    git(root, "merge", "-q", "--ff-only", "fix")
    # pushed as a new branch: one update from the release, rather than from the first parent of the commit pushed
    for name, value in (("GITHUB_REF_TYPE", "branch"), ("GITHUB_REF_NAME", "maint/9.0"), ("XCRAFT_PREVIOUS", "0" * 40)):
        monkeypatch.setenv(name, value)
    locked()
    assert not devbuilds.developed(Project.find())


@pytest.mark.usefixtures("me")
def should_take_no_builds_of_master_on_a_preview_merging_a_topic_branch_master_merged(root: Path) -> None:
    commit_base(root)
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    git(root, "checkout", "-qb", "topic")
    edit(root, "topic", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qam", "topic")
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--no-ff", "topic")
    locked()
    # the topic commit master merged gives the preview none of master's builds: its own number
    git(root, "checkout", "-q", "preview/qcow2")
    git(root, "merge", "-q", "--no-commit", "topic")
    assert update() == {"trivial": 1, "with-deps": "1.0.qcow2.1"}
    git(root, "commit", "-qm", "topic")
    # master merged: its build, of the same key
    git(root, "merge", "-q", "--no-commit", "master")
    assert update() == {"trivial": 1, "with-deps": 2}


def should_reuse_the_main_branch_build_until_its_inputs_change(root: Path) -> None:
    code, output = xcraft("reuse", "with-deps")
    assert code == 1
    assert "reusing builds needs the main branch, master, in a git repository" in output
    assert xcraft("build")[0] == 0  # the builds of the main branch
    built_on_all_architectures()
    commit_base(root)
    base = buildid.read(Project.find())
    git(root, "checkout", "-qb", "feature")
    code, output = xcraft("reuse", "trivial")
    assert code == 0, output
    assert output.splitlines()[-1] == "trivial: already uses build +b1 from master"
    edit(root, "changed")
    assert update() == {"trivial": 2, "with-deps": 2}
    # with-deps, built against trivial, reuses its build, accepting the change
    code, output = xcraft("reuse", "with-deps")
    assert code == 0, output
    assert output.splitlines()[-1] == "with-deps: reusing build +b1 from master"
    deps = buildid.read(Project.find())["with-deps"]
    assert (deps.number, deps.key) == (1, base["with-deps"].key)
    assert deps.accepts
    assert (
        f'with-deps.build = 1\nwith-deps.key = "{deps.key}"\nwith-deps.accepts = "{deps.accepts}"\n'
        'with-deps.reused = "manual"\n' in (root / "xcraft.builds").read_text()
    )
    # kept while the key is the accepted one, committed or not: a main branch's build, not a development one
    assert update() == {"trivial": 2, "with-deps": 1}
    git(root, "commit", "-qam", "reused")
    assert update() == {"trivial": 2, "with-deps": 1}
    # not once the main branch has another build, merged
    git(root, "checkout", "-q", "master")
    builds = load_builds(Project.find())
    builds.ids["with-deps"] = BuildId(number=2, key="ef" * 32)
    save_builds(Project.find(), builds)
    git(root, "commit", "-qam", "renumbered")
    git(root, "checkout", "-q", "feature")
    git(root, "merge", "-q", "-X", "ours", "-m", "merged", "master")
    assert update() == {"trivial": 2, "with-deps": 3}
    git(root, "reset", "-q", "--hard", "HEAD~")
    assert built("with-deps") == ["trivial-1.0-1+b2~1.dev.xcpng8.99.noarch.rpm"]
    assert "with-deps-1.0-1+b1.xcpng8.99.noarch.rpm" in {
        p.name for p in root.glob(".xcraft/cache/builds/*/*/with-deps/*/RPMS/*/*.rpm")
    }
    # until it changes otherwise
    edit(root, "changed again")
    assert update() == {"trivial": 2, "with-deps": 2}
    assert not buildid.read(Project.find())["with-deps"].accepts
    # a package changed itself is not reused: its number stays, only its key follows
    code, output, errors = streams("reuse", "trivial")
    assert code == 0, errors
    assert (
        "warning: trivial: the package files changed, so the build of master can't be reused. The build number "
        "stays +b2; the build key reflects the current dependencies."
    ) in " ".join(errors.split())
    assert "warning" not in output


def should_reuse_the_builds_built_against_a_changed_package_of_ours(root: Path) -> None:
    assert xcraft("build")[0] == 0  # the builds of the main branch
    commit_base(root)
    base = buildid.read(Project.find())
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed")  # trivial, which with-deps is built against, like xen and xapi
    assert update() == {"trivial": 2, "with-deps": 2}
    code, output = xcraft("reuse", "--built-against", "trivial")
    assert code == 0, output
    # the main branch built it for the host's architecture only: it fails on the other, where it is never made again
    project = Project.find()
    other = next(p for p in project.all_platforms() if p.arch != ARCH)
    assert output.splitlines()[-1].startswith(
        f"warning: with-deps: build +b1 of master is neither cached nor in the remote storage for {other.arch}."
    ), output
    deps = buildid.read(project)["with-deps"]
    assert (deps.number, deps.key) == (1, base["with-deps"].key)
    assert deps.accepts
    # not once it has it, like built on a host of the architecture, and fetched
    key = cache_keys(project)["with-deps"]
    shutil.copytree(cached_build(project, "with-deps", key), cached_build(other, "with-deps", key))
    assert scheduler.missing_builds(project, ["with-deps"]) == {}
    # trivial itself is built again
    assert update() == {"trivial": 2, "with-deps": 1}
    # not one whose build environment changed too, like by an upstream package trivial requires now: said, with the
    # way to reuse it anyway
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nRequires: toytool"))
    code, output, errors = streams("reuse", "--built-against", "trivial")
    assert code == 0, errors
    assert (
        "warning: with-deps: not reusing its build of master: its build environment changed: toyrec, toytool"
    ) in " ".join(errors.split())
    assert (
        "hint: when these changes don't need a rebuild either, xcraft reuse with-deps keeps their builds anyway"
    ) in " ".join(errors.split())
    assert update() == {"trivial": 2, "with-deps": 2}
    # a reuse of the main branch which a change of trivial ends: the new build ID hints at keeping it
    assert xcraft("reuse", "with-deps")[0] == 0
    git(root, "commit", "-qam", "reused")
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "feature")
    git(root, "checkout", "-q", "feature")
    edit(root, "changed again")
    code, output, errors = streams("build", "--ids")
    assert code == 0, errors
    assert "updated the build IDs: trivial +b3, with-deps +b2\n" in output
    assert (
        "hint: with-deps no longer reuses its build of master: when the changes don't need a rebuild, "
        "xcraft reuse with-deps keeps it"
    ) in " ".join(errors.split())
    # not a package changed otherwise
    edit(root, "changed too", name="with-deps")
    assert update() == {"trivial": 3, "with-deps": 2}
    code, output = xcraft("reuse", "--built-against", "trivial")
    assert code == 0, output
    assert "reuses" not in output


def should_take_the_records_of_the_builds_of_the_main_branch_lost_with_a_merge_conflict(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    needs_toyrun(root)  # which trivial's build records
    assert xcraft("build")[0] == 0  # the builds of the main branch
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    path = builds_path(Project.find())
    # in the shared entries, or in those of the architecture of the host, when not the first one of the project
    recorded = [
        line for line in path.read_text().splitlines() if re.match(r'trivial\.(\w+\.)?requires\."trivial"', line)
    ]
    assert recorded, path.read_text()
    # a merge conflict on all the lines of trivial, which drops them, what its build recorded included
    text = path.read_text()
    block = "".join(f"{line}\n" for line in text.splitlines() if line.startswith("trivial."))
    path.write_text(text.replace(block, f"<<<<<<< ours\n{block}=======\n{block}>>>>>>> theirs\n"))
    roots, run = [], resolution._run

    def counted(
        project: Project, data: dict[str, object], *, show: str, rpms: Sequence[Path] = (), quiet: bool = False
    ) -> Resolved:
        if "runtime" in data:
            roots.append(project.arch)
        return run(project, data, show=show, rpms=rpms, quiet=quiet)

    monkeypatch.setattr(resolution, "_run", counted)
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    # numbered as on the main branch, whose build it has, with what it recorded
    assert path.read_text() == text
    # with what it recorded from the start: the build roots are those of the main branch, not resolved again
    assert roots == []
    # and from no lock: the records are rendered with the specs, which the image of the host pinned first parses
    (root / "xcraft.lock").unlink()
    code, output = xcraft("build", "--ids")
    assert code == 0, output


def should_reuse_the_main_branch_build_a_rebuild_makes_the_same(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="xcraft")
    # with its own release in a dependency of another name, like the config() ones, or those of python3 packages, and
    # in that on a package it replaces
    spec = root / "base/with-deps/with-deps.spec"
    spec.write_text(
        spec.read_text().replace(
            "BuildArch:",
            "Provides: with-deps-alias = %{version}-%{release}\n"
            "Obsoletes: with-deps-old < %{version}-%{release}\nBuildArch:",
        )
    )
    write_spec(root, "top", "with-deps")
    assert xcraft("build")[0] == 0  # the builds of the main branch
    commit_base(root)
    base = buildid.read(Project.find())
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed")
    # with-deps, built against trivial, made the same, keeps its own build ID with --no-reuse: as when another
    # architecture lacks the build of master
    code, output = xcraft("build", "--no-reuse")
    assert code == 0, output
    assert "updated the build IDs: top +b2, trivial +b2, with-deps +b2\n" in output
    assert output.splitlines()[-1] == "3 built"
    for build in root.glob(f".xcraft/cache/builds/*/{ARCH}/*/*+b2*"):
        shutil.rmtree(build)
    # not one not as its manifest lists it
    (manifest,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/with-deps/*+b1*/manifest.asc")
    manifest.rename(aside := root / "manifest.asc")
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "reusing" not in output
    assert buildid.read(Project.find())["with-deps"].accepts is None
    aside.rename(manifest)
    for build in root.glob(f".xcraft/cache/builds/*/{ARCH}/*/*+b2*"):
        shutil.rmtree(build)
    # nor without the tests of its spec, which the next builds would never run
    code, output = xcraft("build", "--nocheck")
    assert code == 0, output
    assert "reusing" not in output
    assert buildid.read(Project.find())["with-deps"].accepts is None
    # it reuses its build otherwise, accepting the change
    code, output = xcraft("build")
    assert code == 0, output
    assert "✓ with-deps rebuild matched +b1, reusing +b1" in output
    # top, built against with-deps only, keeps its build
    assert "= top keeps its build +b1\n" in output
    assert output.splitlines()[-1] == "1 built, 1 reused, 1 cached"
    ids = buildid.read(Project.find())
    assert ids["top"] == base["top"]
    assert (ids["with-deps"].number, ids["with-deps"].key) == (1, base["with-deps"].key)
    assert ids["with-deps"].accepts
    assert ids["with-deps"].reused == "identical"
    # not trivial, which changed itself, and is not compared
    assert "trivial: not the same" not in caplog.text
    assert (ids["trivial"].number, ids["trivial"].accepts) == (2, None)
    # nothing to build again
    assert xcraft("build") == (0, "3 cached\n")


def should_compare_the_packages_with_their_release_in_their_files_with_its_build_number(
    root: Path, tmp_path: Path
) -> None:
    config = root / "xcraft.toml"
    config.write_text('release_in_files = ["with-deps"]\n' + config.read_text())
    # with the file of trivial too, for its rebuild to differ when that changes
    spec = root / "base/with-deps/with-deps.spec"
    spec.write_text(
        spec.read_text().replace(
            'echo "with-deps" > with-deps.txt', "(echo %{release}; cat /usr/share/trivial/hello.txt) > with-deps.txt"
        )
    )
    assert xcraft("build")[0] == 0  # the builds of the main branch
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    trivial = root / "base/trivial/trivial.spec"
    original = trivial.read_text()
    trivial.write_text(original.replace("Summary: Trivial", "Summary: Still trivial"))
    code, output = xcraft("build")
    assert code == 0, output
    assert "✓ with-deps rebuild matched +b1, reusing +b1" in output
    assert output.splitlines()[-1] == "1 built, 1 reused"
    assert buildid.read(Project.find())["with-deps"].reused == "identical"
    # not the same: built again, with its own number
    trivial.write_text(original.replace('echo "hello"', 'echo "hello again"'))
    code, output = xcraft("build")
    assert code == 0, output
    again = "↻ with-deps: it doesn't reuse its build +b1, so it's built again as +b2~1.dev"
    assert again in output
    assert "✓ with-deps built" in output
    (build,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/with-deps/*+b2~1.dev")
    container.run(
        Project.find(),
        "payload",
        "rpm2cpio /build/RPMS/*/with-deps-*.rpm | cpio -i --quiet --to-stdout '*with-deps.txt' > /out/content",
        volumes=[f"{build}:/build:ro", f"{tmp_path}:/out"],
    )
    assert (tmp_path / "content").read_text() == "1+b2~1.dev.xcpng8.99\nhello again\n"
    assert xcraft("build") == (0, "2 cached\n")
    # once only: the next build of the same inputs is not compared again
    shutil.rmtree(build)
    code, output = xcraft("build")
    assert code == 0, output
    assert "✓ with-deps built" in output
    assert again not in output
    # nor one of the package itself changed
    spec.write_text(spec.read_text().replace("Summary: Package", "Summary: Changed package"))
    code, output = xcraft("build")
    assert code == 0, output
    assert "✓ with-deps built" in output
    assert "built again" not in output


def should_not_reuse_a_build_for_inputs_changed_during_its_comparison(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert xcraft("build")[0] == 0  # the builds of the main branch
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed")
    # trivial changed again while with-deps, built against the first change, is compared, which cannot be timed
    compare = checks.differences

    def edited(project: Project, name: str, key: str, other: str) -> list[str]:
        edit(root, "changed again")
        return compare(project, name, key, other)

    monkeypatch.setattr(checks, "differences", edited)
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "✓ with-deps rebuild matched +b1, reusing +b1" in output
    monkeypatch.setattr(checks, "differences", compare)
    # reused for what it was compared with, not the trivial changed again: built again
    assert update()["with-deps"] == 2


def should_end_the_reuses_accepted_with_builds_not_used(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="xcraft")
    # top, built against trivial and with-deps, differs when their releases do
    write_spec(root, "top", "trivial\nBuildRequires: with-deps")
    spec = root / "base/top/top.spec"
    release = "$(rpm -q --qf '%%{RELEASE}' {})"
    same = f"[ {release.replace('{}', 'trivial')} = {release.replace('{}', 'with-deps')} ]"
    spec.write_text(
        spec.read_text().replace("\n%files", f"\n{same} || echo differ > %{{buildroot}}/usr/share/doc/top\n%files")
    )
    assert xcraft("build")[0] == 0  # the builds of the main branch
    built_on_all_architectures()
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed")
    code, output = xcraft("reuse", "top")
    assert code == 0, output
    assert update() == {"top": 1, "trivial": 2, "with-deps": 2}
    # with-deps is made the same, and reused: top was not accepted with that build, and is not made the same with it
    code, output = xcraft("build")
    assert code == 0, output
    assert "top: stops reusing +b1, as with-deps now reuses its earlier build" in output
    assert "top: not the same as its build +b1: top.noarch: /usr/share/doc/top: FILEDIGESTS" in caplog.text
    assert output.splitlines()[-1] == "2 built, 1 reused"
    assert update() == {"top": 2, "trivial": 2, "with-deps": 1}


def should_compare_the_builds_but_for_the_releases_of_what_they_provide(root: Path, tmp_path: Path) -> None:
    # their own, required with their release, another build, or another version than they provide; and in their
    # scriptlets and triggers, their own, or another package, or a path of another, with the same release
    provides = "Provides: toy-other = 999\n"
    requires = {
        "same": "toy", "build": "trivial", "version": "toy-other", "path": "toy", "trigger": "toy", "links": "toy",
        "lang": "toy", "verify": "toy",
    }  # fmt: skip
    scripts = {
        "path": "%post\ntest -e /opt/other-%{version}-%{release}\n",
        "trigger": "%triggerin -- trivial = %{version}-%{release}\ntrue\n",
        # the same files, linked to another one
        "links": "%install\nmkdir %{buildroot}/opt; for f in a b c; do echo same > %{buildroot}/opt/$f; done\n"
        "ln -f %{buildroot}/opt/a %{buildroot}/opt/%{lua: print(rpm.expand('%{autorev}') == '+b1' and 'b' or 'c')}\n",
        # the same file, installed for another language
        "lang": "%install\nmkdir %{buildroot}/opt; echo same > %{buildroot}/opt/a\n",
        # and verified otherwise
        "verify": "%install\nmkdir %{buildroot}/opt; echo same > %{buildroot}/opt/a\n",
    }
    for name, required in requires.items():
        script = scripts.get(
            name, "%post\ntest -e /opt/%{name}-%{version}-%{release}\n%triggerin -- toy = %{version}-%{release}\ntrue\n"
        )
        (tmp_path / f"{name}.spec").write_text(
            f"Name: toy\nVersion: 1\nRelease: 1%{{autorev}}\nSummary: test\nLicense: MIT\nBuildArch: noarch\n{provides}"
            f"Requires: {required} = %{{version}}-%{{release}}\n%description\ntest\n{script}%files\n"
            + {
                "links": "/opt/*\n",
                "lang": "%lang(%{lua: print(rpm.expand('%{autorev}') == '+b1' and 'fr' or 'de')}) /opt/a\n",
                "verify": "%{lua: print(rpm.expand('%{autorev}') == '+b1' and '%verify(not md5)' or '')} /opt/a\n",
            }.get(name, "")
        )
    project = Project.find()
    container.run(
        project,
        "payloads",
        "set -e; for s in /out/*.spec; do for n in 1 2; do rpmbuild -bb --define '_topdir /tmp/rpmbuild'"
        ' --define "autorev +b$n" --define "_rpmdir /out/$(basename $s .spec)/$n" $s; done; done',
        volumes=[f"{tmp_path}:/out"],
    )

    def differences(name: str) -> list[str]:
        builds = [(tmp_path / name / n, f"+b{n}") for n in ("1", "2")]
        return checks.compare(project, "toy", builds[0], builds[1])

    assert differences("same") == []
    for name in ("build", "version"):
        assert [d for d in differences(name) if d.startswith(f"toy.noarch: require: {requires[name]}")], name
    assert differences("path") == ["toy.noarch: postin"]
    assert differences("trigger") == ["toy.noarch: triggerversion"]
    assert differences("lang") == ["toy.noarch: /opt/a: FILELANGS"]
    assert differences("verify") == ["toy.noarch: /opt/a: FILEVERIFYFLAGS"]
    assert differences("links") == [
        "toy.noarch: hard links: /opt/a /opt/b only in one",
        "toy.noarch: hard links: /opt/a /opt/c only in one",
    ]


def should_not_reuse_builds_of_packages_with_ignored_files(root: Path) -> None:
    # in the key, which hashes all the files: not reused, or only this machine would accept its key
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    (root / ".git/info/exclude").write_text("*.orig\n")
    (root / "base/with-deps/with-deps.spec.orig").write_text("left by patch")
    code, output = xcraft("reuse", "with-deps")
    assert code == 0, output
    assert "warning: with-deps: the package files changed, so the build of master can't be reused" in output


def should_not_reuse_builds_of_files_changed_through_links(root: Path) -> None:
    # a file of with-deps, which is the one of trivial
    (root / "base/trivial/notes").write_text("notes")
    (root / "base/with-deps/notes").symlink_to("../trivial/notes")
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    (root / "base/trivial/notes").write_text("changed")
    code, output = xcraft("reuse", "with-deps")
    assert code == 0, output
    assert "warning: with-deps: the package files changed, so the build of master can't be reused" in output


def should_reuse_builds_across_upstream_updates(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # a script run by toyrun, upstream, which rpm generates a requirement on: with-deps is built against toyrun
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text()
        .replace('echo "hello" > hello.txt', 'printf "#!/usr/bin/toyrun\\necho hello\\n" > hello.sh')
        .replace("cp %{name}-%{version}/hello.txt %{buildroot}/usr/share/%{name}/",
                 "install -m 755 %{name}-%{version}/hello.sh %{buildroot}/usr/share/%{name}/")
        .replace("/usr/share/%{name}/hello.txt", "/usr/share/%{name}/hello.sh")
    )  # fmt: skip
    # locked before its update, published to stay so before trivial requires it
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["toyrun"]\n')
    lock = load_lock(Project.find())
    lock.sources["toyrun"] = "1-1"
    save_lock(Project.find(), lock)
    assert xcraft("build", "with-deps")[0] == 0
    built_on_all_architectures()
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    assert xcraft("lock", "--update", "toyrun")[0] == 0
    # of the toys, of gpgcheck = false: their signatures are not checked
    assert "toyrun" in load_lock(Project.find()).unsigned[ARCH]
    assert update() == {"trivial": 1, "with-deps": 2}
    # not for other updates
    code, output = xcraft("reuse", "--built-against", "trivial-upstream")
    assert code == 1
    assert "these packages aren't locked: trivial-upstream" in output
    code, output = xcraft("reuse", "--built-against", "glibc")
    assert code == 0, output
    assert update() == {"trivial": 1, "with-deps": 2}
    # not with other scripts of the builds, like those of a newer xcraft, which the keys cover too
    with monkeypatch.context() as patch:
        patch.setattr(buildkey, "RECIPE", "the recipe of another xcraft")
        code, output = xcraft("reuse", "--built-against", "toyrun")
        assert code == 0, output
        assert "reuses" not in output
    update()
    code, output = xcraft("reuse", "--built-against", "toyrun")
    assert code == 0, output
    assert output.splitlines()[-1] == "with-deps: reusing build +b1 from master"
    assert update() == {"trivial": 1, "with-deps": 1}
    # and again, merged in the main branch, for the next update
    git(root, "commit", "-qam", "reused")
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--ff-only", "feature")
    git(root, "checkout", "-qb", "next")
    lock = load_lock(Project.find())
    lock.sources["toyrun"] = "3-1"  # what the builds would get, which the keys only know from the lock
    for pins in lock.binaries.values():
        pins |= {
            n: p.model_copy(update={"evr": "3-1", "sha256": "3" * 64}) for n, p in pins.items() if p.source == "toyrun"
        }
    save_lock(Project.find(), lock)
    assert update() == {"trivial": 1, "with-deps": 2}
    assert buildid.reuse(Project.find(), [], ["toyrun"]) == ["with-deps"]
    assert update() == {"trivial": 1, "with-deps": 1}


def should_update_the_build_ids_without_building(root: Path) -> None:
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert set(load_builds(Project.find()).ids) == {"trivial", "with-deps"}
    assert "updated the build IDs: trivial +b1, with-deps +b1" in output
    assert xcraft("build", "--ids")[1].endswith("the build IDs are up to date\n")
    # a change, which --locked refuses, then updates the IDs of trivial and of with-deps, built against it
    key = load_builds(Project.find()).ids["trivial"].key
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello"', 'echo "hello again"'))
    code, output = xcraft("build", "--ids", "--locked")
    assert code == 1
    assert "the build IDs would change, but --locked forbids it: trivial, with-deps" in output
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "updated the build IDs: trivial +b1, with-deps +b1" in output
    assert load_builds(Project.find()).ids["trivial"].key != key
    assert not (root / ".xcraft/cache/builds").exists()  # nothing built
    code, output = xcraft("build", "trivial", "--ids")
    assert code == 2
    assert "--ids updates build IDs for all packages" in " ".join(output.replace("│", "").split())


def should_keep_the_dune_cache_of_development_builds_asking_for_it(root: Path) -> None:
    # the cache of dune of trivial, which writes in it like dune: kept on this machine, for the development builds
    # with --dune-cache only, but for the builds without dune
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text().replace(
            'echo "hello" > hello.txt',
            'echo "hello" > hello.txt\n'
            'test -z "${DUNE_CACHE_ROOT:-}" || echo "$DUNE_CACHE $DUNE_CACHE_STORAGE_MODE" > "$DUNE_CACHE_ROOT/entry"',
        )
    )
    code, output = xcraft("build")
    assert code == 0, output
    caches = root / ".xcraft/dune-cache"
    assert not caches.exists() or not any(caches.iterdir())
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    spec.write_text(f"# changed\n{spec.read_text()}")
    for marker in (root / ".xcraft/last-use").rglob("*"):  # used long ago, then by the next build
        os.utime(marker, (0, 0))
    code, output = xcraft("build", "--dune-cache")
    assert code == 0, output
    assert (caches / "trivial/entry").read_text() == "enabled copy\n"
    assert [p.name for p in caches.iterdir()] == ["trivial"]  # not with-deps, without dune
    assert xcraft("clean", "trivial")[0] == 0
    assert (caches / "trivial/entry").exists()
    assert xcraft("clean", "trivial", "--keep-days", "0")[0] == 0
    assert not (caches / "trivial").exists()


@pytest.mark.usefixtures("me")
def should_number_a_preview_from_the_fetched_tip_of_master_only(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    a = git(root, "rev-parse", "HEAD")
    assert xcraft("branch", "preview", "qcow2")[0] == 0
    # master fast-forwarded to B through X, a commit whose numbers CI never gave
    git(root, "checkout", "-qb", "topic")
    for message in ("X", "B"):
        edit(root, message, name="with-deps")
        assert update() == {"trivial": 1, "with-deps": 2}
        git(root, "commit", "-qam", message)
    x = git(root, "rev-parse", "HEAD^")
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--ff-only", "topic")
    monkeypatch.setenv("XCRAFT_PREVIOUS", a)
    locked()
    monkeypatch.delenv("XCRAFT_PREVIOUS")
    # pushed as a new preview, which CI tells by zeros, it starts from the tip of master, which it must have
    git(root, "checkout", "-q", "preview/qcow2")
    monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
    monkeypatch.setenv("GITHUB_REF_NAME", "preview/qcow2")
    monkeypatch.setenv("XCRAFT_PREVIOUS", "0" * 40)
    with pytest.raises(branches.BranchError, match="the checkout doesn't descend from master, which a new preview"):
        locked()
    monkeypatch.delenv("XCRAFT_PREVIOUS")
    monkeypatch.delenv("GITHUB_REF_NAME")
    # X, behind the tip of master, gives its build to none: the preview numbers it
    git(root, "merge", "-q", "--no-commit", x)
    with pytest.raises(buildid.LockedBuildIdError, match="build IDs would change, but --locked forbids it: with-deps"):
        locked()
    assert update() == {"trivial": 1, "with-deps": "1.0.qcow2.1"}
    git(root, "reset", "-q", "--hard")
    # the tip of master gives its own
    git(root, "merge", "-q", "--no-commit", "master")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qm", "merge master")
    locked()
    # whatever master becomes after
    git(root, "checkout", "-q", "master")
    edit(root, "C", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 3}
    git(root, "commit", "-qam", "C")
    # a scheduled build of master, or of the preview, without the branch before: their own build IDs
    monkeypatch.setenv("GITHUB_REF_NAME", "master")
    locked()
    git(root, "checkout", "-q", "preview/qcow2")
    monkeypatch.setenv("GITHUB_REF_NAME", "preview/qcow2")
    before = (root / "xcraft.builds").read_text()
    locked()
    update()
    assert (root / "xcraft.builds").read_text() == before


def should_refuse_to_number_without_the_inputs_it_needs(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    edit(root, "feature")
    # the xcraft.builds of master, which the checkout has, unreadable
    blob = git(root, "rev-parse", "master:xcraft.builds")
    (root / ".git/objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(branches.BranchError, match="can't be read"):
        update()
    # a push of a topic branch without master, like a shallow clone, checks nothing; a push to master, or a pull
    # request to it, needs it
    git(root, "branch", "-qD", "master")
    monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
    monkeypatch.setenv("GITHUB_REF_NAME", "feature")
    update()
    monkeypatch.setenv("GITHUB_REF_NAME", "master")
    with pytest.raises(branches.BranchError, match="master isn't fetched"):
        update()
    monkeypatch.delenv("GITHUB_REF_NAME")
    monkeypatch.setenv("GITHUB_BASE_REF", "master")
    with pytest.raises(branches.BranchError, match="master isn't fetched"):
        update()


def should_keep_only_the_key_accepted_from_the_worktree_for_a_reused_build(root: Path) -> None:
    commit_base(root)
    project = Project.find()
    base = buildid.read(project)["with-deps"]
    git(root, "checkout", "-qb", "feature")
    edit(root, "feature")
    assert update() == {"trivial": 2, "with-deps": 2}
    key = buildid.read(project)["with-deps"].key
    builds = load_builds(project)
    builds.ids["with-deps"] = base.model_copy(update={"accepts": key, "reused": "manual", "evr": "9.9-9"})
    save_builds(project, builds)
    assert update() == {"trivial": 2, "with-deps": 1}
    i = buildid.read(project)["with-deps"]
    assert (i.key, i.accepts, i.reused, i.evr) == (base.key, key, "manual", base.evr)
    # not for a package changed itself since the commit it is numbered from: a new build, whatever the file says
    edit(root, "with-deps changed", name="with-deps")
    key = buildkey.key(buildkey.Inputs(project).of({"with-deps"}, buildid.read(project)), "with-deps")
    builds = load_builds(project)
    builds.ids["with-deps"] = base.model_copy(update={"accepts": key, "reused": "manual"})
    save_builds(project, builds)
    assert update() == {"trivial": 2, "with-deps": 2}
    assert not buildid.read(project)["with-deps"].accepts


def renumber(root: Path, old: str, numbers: dict[str, str]) -> None:
    """Give the build numbers `numbers`, like {"trivial": "3"}, by hand, rewriting the branch at `old`: with the keys
    of the sources and of those numbers, and the history of `old` and of the build IDs. The epoch-version-releases are
    those xcraft build --ids gave.
    """
    project = Project.find()
    builds, inputs = load_builds(project), buildkey.Inputs(project, buildkey.directories(project, source_trees=False))
    for component in components(inputs.deps):
        of = inputs.of(component, builds.ids)
        for name in sorted(component):
            number, sub = (*(int(n) for n in (numbers.get(name) or str(builds.ids[name].build)).split(".")), 0)[:2]
            update = {"number": number, "sub": sub, "key": buildkey.key(of, name), "accepts": None, "reused": None}
            builds.ids[name] = builds.ids[name].model_copy(update=update)
    builds.history = buildid.history((parse_builds(git(root, "show", f"{old}:xcraft.builds")),), builds.ids)
    save_builds(project, builds)


def rewrite_of(root: Path) -> tuple[str, str]:
    """Make master A, B changing trivial, C releasing 1.0-2 of it, fetched, and check out a rewrite of B and C on A,
    changing trivial otherwise, numbered by xcraft from A: return A and C.
    """
    commit_base(root)
    a = git(root, "rev-parse", "HEAD")
    edit(root, "B")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "B")
    set_spec(root, "Release", "2%{?dist}")
    assert update() == {"trivial": 1, "with-deps": 3}
    git(root, "commit", "-qam", "C")
    c = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/master", c)
    git(root, "checkout", "-q", "-b", "rewrite", a)
    edit(root, "B rewritten")
    # numbered from A, without the builds of B and C
    assert update() == {"trivial": 2, "with-deps": 2}
    return a, c


def check_against(rev: str) -> tuple[int, str]:
    """Check the build IDs against `rev` with xcraft build --ids --check-against, and return its code and output,
    checking it changed nothing.
    """
    before = builds_path(Project.find()).read_text()
    code, output = xcraft("build", "--ids", "--check-against", rev)
    assert builds_path(Project.find()).read_text() == before
    return code, " ".join(output.split())


def numbered_after(monkeypatch: pytest.MonkeyPatch, old: str) -> dict[str, int | str]:
    """Update the build IDs after `old`, the tip a rewrite replaces, as $XCRAFT_PREVIOUS tells, and return their
    numbers.
    """
    with monkeypatch.context() as m:
        m.setenv("XCRAFT_PREVIOUS", old)
        return update()


def should_number_a_rewrite_of_master_after_the_tip_it_replaces(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, c = rewrite_of(root)
    # numbered from A, the numbers of B, given again
    code, output = check_against(c)
    assert code == 1
    assert "the build IDs would change, but --locked forbids it: trivial, with-deps" in output
    # after C, as a commit descending from it: the next numbers, with the history of C, of 1.0-2 of trivial too
    assert numbered_after(monkeypatch, c) == {"trivial": 3, "with-deps": 4}
    project = Project.find()
    assert load_builds(project).history["trivial"] == {"1.0-2": "1"}
    code, output = check_against(c)
    assert code == 0, output
    assert f"the build IDs are up to date after {c}, which they rewrite" in output
    # never skipping numbers, nor a maintenance build on master, nor a number below
    good = builds_path(project).read_text()
    for numbers in ({"trivial": "5"}, {"trivial": "3.1"}, {"trivial": "1"}):
        renumber(root, c, numbers)
        code, output = check_against(c)
        assert code == 1
        assert "the build IDs would change, but --locked forbids it: trivial" in output
    # nor another history, key or source epoch-version-release
    builds_path(project).write_text(good.replace('trivial.previous."1.0-2" = 1\n', ""))
    code, output = check_against(c)
    assert code == 1
    assert "the history of the build numbers would change, but --locked forbids it: trivial" in output
    key = parse_builds(good).ids["with-deps"].key
    for old, new in ((key, "ab" * 32), ('trivial.evr = "1.0-1"', 'trivial.evr = "1.0-3"')):
        builds_path(project).write_text(good.replace(old, new))
        code, output = check_against(c)
        assert code == 1
        assert "the build IDs would change, but --locked forbids it" in output
    # a commit it doesn't have
    builds_path(project).write_text(good)
    code, output = check_against("1" * 40)
    assert code == 1
    assert "the branch rewritten, isn't fetched" in output
    code, output = xcraft("build", "trivial", "--check-against", c)
    assert code == 2
    assert "Add --ids" in output


def should_keep_the_build_of_the_tip_replaced_with_its_key(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, c = rewrite_of(root)
    project = Project.find()
    # trivial as in C, 1.0-2: both keep their builds of C
    git(root, "checkout", c, "--", "base/trivial")
    assert numbered_after(monkeypatch, c) == {"trivial": 1, "with-deps": 3}
    assert load_builds(project).ids == parse_builds(git(root, "show", f"{c}:xcraft.builds")).ids
    assert check_against(c)[0] == 0
    # rather than a new build
    renumber(root, c, {"with-deps": "4"})
    code, output = check_against(c)
    assert code == 1
    assert "the build IDs would change, but --locked forbids it: with-deps" in output


def should_refuse_a_rewrite_of_another_main_branch_or_without_its_build_ids(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, c = rewrite_of(root)
    numbered_after(monkeypatch, c)
    assert check_against("origin/master")[0] == 0
    # its xcraft.toml naming another main branch, like a version branch, whose build IDs it has
    toml = root / "xcraft.toml"
    text = toml.read_text()
    toml.write_text(f'main_branch = "9.0"\n{text}')
    git(root, "branch", "9.0", "origin/master")
    code, output = check_against("origin/master")
    assert code == 1
    assert 'has main_branch = "master", but the checkout "9.0"' in output
    toml.write_text(text)
    # a tip without xcraft.builds: it may have given any number
    git(root, "stash", "-q")
    git(root, "checkout", "-q", "-b", "without", "origin/master")
    git(root, "rm", "-q", "xcraft.builds")
    git(root, "commit", "-qm", "without")
    git(root, "checkout", "-q", "rewrite")
    git(root, "stash", "pop", "-q")
    code, output = check_against("without")
    assert code == 1
    assert "the branch rewritten, has no xcraft.builds: its numbers can't be checked" in output


def should_refuse_a_blank_commit_to_check_against(root: Path) -> None:
    rewrite_of(root)
    for args in (("--ids", "--check-against", ""), ("--check-against", " ")):
        before = builds_path(Project.find()).read_text()
        code, output = xcraft("build", *args)
        assert code == 2
        assert "--check-against needs the commit of the branch" in " ".join(output.split())
        assert builds_path(Project.find()).read_text() == before


def should_check_a_rewrite_pushed_in_ci_and_number_after_it(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a, c = rewrite_of(root)
    git(root, "commit", "-qam", "B rewritten")
    # a topic branch is rewritten freely: numbered as any
    for name, value in (("GITHUB_REF_TYPE", "branch"), ("GITHUB_REF_NAME", "topic"), ("XCRAFT_PREVIOUS", c)):
        monkeypatch.setenv(name, value)
    locked()
    # master is not: numbered after the tip it replaces, as by any push, without the numbers it gave again
    monkeypatch.setenv("GITHUB_REF_NAME", "master")
    with pytest.raises(buildid.LockedBuildIdError, match="the build IDs would change, but --locked forbids it: tri"):
        locked()
    # in the pre-push hook too, against the branch as last fetched, which xcraft build --ids numbers after
    monkeypatch.delenv("GITHUB_REF_NAME")
    monkeypatch.delenv("XCRAFT_PREVIOUS")
    monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/master")
    with pytest.raises(buildid.LockedBuildIdError, match="the build IDs would change"):
        locked()
    assert update() == {"trivial": 3, "with-deps": 4}
    git(root, "commit", "-qam", "renumbered")
    locked()
    rewritten = builds_path(Project.find()).read_text()
    monkeypatch.delenv("PRE_COMMIT_REMOTE_BRANCH")
    monkeypatch.setenv("GITHUB_REF_NAME", "master")
    monkeypatch.setenv("XCRAFT_PREVIOUS", c)
    locked()
    # a commit before the push CI doesn't have
    monkeypatch.setenv("XCRAFT_PREVIOUS", "1" * 40)
    with pytest.raises(branches.BranchError, match="the branch before the push, isn't fetched"):
        locked()
    # pushed: the next baseline, its own build IDs in a fresh checkout, the pushes after numbered from it, as always
    monkeypatch.delenv("XCRAFT_PREVIOUS")
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    locked()
    assert update() == {"trivial": 3, "with-deps": 4}
    assert builds_path(Project.find()).read_text() == rewritten
    tip = git(root, "rev-parse", "HEAD")
    edit(root, "after")
    assert update() == {"trivial": 4, "with-deps": 5}
    git(root, "commit", "-qam", "after")
    monkeypatch.setenv("XCRAFT_PREVIOUS", tip)
    locked()
    # skipping a number: refused, by xcraft build --ids --check-against too
    renumber(root, tip, {"trivial": "6"})
    with pytest.raises(buildid.LockedBuildIdError, match="the build IDs would change"):
        locked()
    monkeypatch.delenv("XCRAFT_PREVIOUS")
    monkeypatch.delenv("GITHUB_REF_NAME")
    code, output = check_against(tip)
    assert code == 1
    assert "the build IDs would change, but --locked forbids it: trivial, with-deps" in output
    git(root, "checkout", "-q", "xcraft.builds")
    code, output = check_against(tip)
    assert code == 0, output
    assert f"the build IDs are up to date after {tip}" in output
    assert check_against(a)[0] == 1


@pytest.mark.usefixtures("me")
def should_refuse_to_rewrite_a_preview_an_embargo_or_another_line(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    a = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/master", a)
    start_maintenance(root, a)
    edit(root, "fix")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "fix")
    fixed = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/maint/9.0", fixed)
    # a maintenance branch rewritten: numbered after its tip, with numbers of its own
    git(root, "checkout", "-q", "-b", "rewrite", "HEAD^")
    edit(root, "fix rewritten")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    code, output = check_against(fixed)
    assert code == 1
    assert "the build IDs would change, but --locked forbids it: trivial, with-deps" in output
    assert numbered_after(monkeypatch, fixed) == {"trivial": "1.2", "with-deps": "1.2"}
    assert check_against(fixed)[0] == 0, check_against(fixed)[1]
    for numbers in ({"trivial": "1.3"}, {"trivial": "2"}, {"trivial": "2.1"}):
        renumber(root, fixed, numbers)
        code, output = check_against(fixed)
        assert code == 1
        assert "the build IDs would change, but --locked forbids it: trivial" in output
    # against another line
    code, output = check_against("master")
    assert code == 1
    assert "the branch the checkout goes to, declares no line, but the checkout maintenance" in output
    # a preview, or an embargo branch
    git(root, "checkout", "-q", "-f", "master")
    for kind, branch in (("preview", "preview/qcow2"), ("embargo", "embargo/xsa-1")):
        if kind == "embargo":
            start_maintenance(root, git(root, "rev-parse", "HEAD"), "xsa-1", kind=kind)
        else:
            assert xcraft("branch", kind, "qcow2")[0] == 0
            git(root, "checkout", "-q", branch)
        edit(root, kind)
        update()
        git(root, "commit", "-qam", kind)
        tip = git(root, "rev-parse", "HEAD")
        git(root, "update-ref", f"refs/remotes/origin/{branch}", tip)
        git(root, "checkout", "-q", "--detach", "HEAD^")
        edit(root, f"{kind} rewritten")
        update()
        code, output = check_against(tip)
        assert code == 1
        assert f"{branch} can't be rewritten" in output
        git(root, "checkout", "-q", "-f", "master")
