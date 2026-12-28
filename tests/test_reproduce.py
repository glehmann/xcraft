"""xcraft reproduce: the packages built again, and compared with their builds."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests import commit_base, edit, git, xcraft
from xcraft.builds import buildid, ccache, checks
from xcraft.builds.cache import cache_keys, cached_build
from xcraft.project import Project

if TYPE_CHECKING:
    from pathlib import Path


def built(name: str) -> Path:
    """Return the cached build of `name`, of the current key."""
    project = Project.find()
    return cached_build(project, name, cache_keys(project)[name])


@pytest.mark.usefixtures("real_containers")  # what differs each time
def should_build_the_packages_again_and_find_them_the_same(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # not built yet: nothing to reproduce, and nothing built only to be compared with
    code, output = xcraft("reproduce", "trivial")
    assert code == 1, output
    assert "the builds of trivial are neither cached nor in the remote storage, so they can't be reproduced" in output
    assert not any((root / ".xcraft/cache/builds").glob("*/*/trivial/*"))
    assert xcraft("build", "trivial")[0] == 0
    # its compiler cache, set aside while it is built again, then back
    cached = root / ".xcraft/ccache/trivial/cached"
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text("from the builds before")
    code, output = xcraft("reproduce", "trivial")
    assert code == 0, output
    assert "✓ trivial: rebuild matched the original" in output
    assert "1 reproducible, 0 failed to reproduce" in output
    assert cached.read_text() == "from the builds before"
    # its build stays, the rebuild is dropped
    assert built("trivial").exists()
    assert not (root / ".xcraft/reproduce/trivial/again").exists()
    assert not (root / ".xcraft/reproduce/trivial/aside").exists()
    # or with its compiler cache, quicker, several times, for the differences that come only sometimes, that of the
    # remote storage fetched when there is none, like on a runner
    fetched: list[str] = []
    monkeypatch.setattr(ccache, "fetch_missing", lambda _, name: fetched.append(name))
    code, output = xcraft("reproduce", "trivial", "--with-caches", "--times", "2")
    assert code == 0, output
    assert "✓ trivial: all 2 rebuilds matched the original" in output
    assert fetched == ["trivial", "trivial"]
    assert cached.read_text() == "from the builds before"
    # all put back when it cannot all be set aside, like its compiler cache: nothing removed as a rebuild would be
    cached.parent.parent.chmod(0o555)
    try:
        code, output = xcraft("reproduce", "trivial")
    finally:
        cached.parent.parent.chmod(0o755)
    assert code == 1, output
    assert cached.read_text() == "from the builds before"
    assert built("trivial").exists()
    assert not (root / ".xcraft/reproduce/trivial/aside").exists()


@pytest.mark.usefixtures("real_containers")
def should_keep_the_rebuilds_which_differ_from_their_builds(root: Path) -> None:
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello" > hello.txt', "head -c 16 /dev/urandom > hello.txt"))
    assert xcraft("build", "trivial")[0] == 0
    rpms = sorted(p.read_bytes() for p in (built("trivial") / "RPMS").rglob("*.rpm"))
    code, output = xcraft("reproduce", "trivial")
    assert code == 1, output
    assert "✗ trivial: rebuild differs from the original. See .xcraft/reproduce/trivial/again\n" in output
    assert "hello.txt" in output
    assert "0 reproducible, 1 failed to reproduce" in output
    # its build is the one it was, and the rebuild is kept, to see how they differ
    assert sorted(p.read_bytes() for p in (built("trivial") / "RPMS").rglob("*.rpm")) == rpms
    assert list((root / ".xcraft/reproduce/trivial/again/RPMS").rglob("*.rpm"))


def should_find_what_controls_scriptlets_and_triggers_different(root: Path) -> None:
    spec = root / "base/trivial/trivial.spec"
    text, keys = spec.read_text(), []
    for priority, flag in ((100, ""), (200, "-e ")):
        scripts = f"%post {flag}\n:\n\n%transfiletriggerin -P {priority} -- /usr/share/trivial\n:\n\n%files"
        spec.write_text(text.replace("%files", scripts))
        code, output = xcraft("build", "trivial")
        assert code == 0, output
        keys.append(cache_keys(Project.find())["trivial"])
    differences = checks.differences(Project.find(), "trivial", *keys, labels=("the original", "the rebuild"))
    assert {d for d in differences if d.startswith("trivial.noarch: ")} == {
        "trivial.noarch: postinflags",
        "trivial.noarch: require: rpmlib(ScriptletExpansion) 16777226 4.9.0-1 only in the rebuild",  # of -e
        "trivial.noarch: transfiletriggerpriorities",
    }


@pytest.mark.usefixtures("real_containers")
def should_build_again_the_builds_reused_from_the_main_branch(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert xcraft("build")[0] == 0  # the builds of the main branch
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed")
    # with-deps, built against trivial, built again the same, reuses its build: never made again by xcraft build
    assert xcraft("build")[0] == 0
    assert buildid.read(Project.find())["with-deps"].accepts
    # with trivial, their lines aligned on the longest name, though each is built again alone; in CI, where each build
    # shows when it starts
    monkeypatch.setenv("CI", "true")
    code, output = xcraft("reproduce", "with-deps", "trivial")
    assert code == 0, output
    assert "✓ with-deps: rebuild matched the original" in output
    assert "with-deps | building (1/1)\n" in output
    assert "trivial   | building (1/1)\n" in output
    # still the build of the main branch, which it reuses
    assert buildid.read(Project.find())["with-deps"].accepts
    assert built("with-deps").exists()
