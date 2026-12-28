"""The release users have, the latest snapshot of the stable stage, which its signed inputs tell the commit of: the
main branch adopts its builds when it merges it, and the maintenance branches start from it and merge it.
"""

from __future__ import annotations

import subprocess
from functools import partial
from typing import TYPE_CHECKING

import pytest

from tests import REMOTE, STAGE, commit_base, edit, git, locked, undeclare, update, xcraft
from xcraft import branches
from xcraft.buildenv.buildlock import load_builds, parse_builds, save_builds
from xcraft.builds import buildid
from xcraft.distribution.released import INPUTS, SnapshotInputs, inputs_tree
from xcraft.project import Project
from xcraft.signing import create_dev_key, dev_signer, release_signer
from xcraft.storage import trees

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["REMOTE", "STAGE"]  # which the storage_root fixture sets


@pytest.fixture
def root(storage_root: Path) -> Path:
    """Return the project of storage_root(), whose stable stage is the stage of the test."""
    stable(storage_root)
    return storage_root


def stable(root: Path, storage: str | None = "main") -> None:
    """Make the stage of the test the stable one of the project, of the remote `storage`, or no stage stable."""
    config = root / "xcraft.toml"
    text = config.read_text().split("\n[publish.stable]")[0] + "\n"
    if storage:
        text += f'\n[publish.stable]\nstage = "{STAGE}"\nstorage = "{storage}"\n'
        text += f"\n[publish.stages.{STAGE}]\nwithdrawals = false\n"
    config.write_text(text)


def publish(commit: str | None, *, signed: bool = True, interrupted: bool = False, inputs: str | None = None) -> None:
    """Publish a snapshot of the stable stage as xcraft publish does, made from `commit`: its manifest, then its inputs,
    or the text `inputs`, signed by the key the storage trusts, or else by another one, those of the snapshot before
    when `interrupted` between them.
    """
    project = Project.find()
    storage, latest = project.config.remote["main"], f"repos/9.0/{STAGE}/latest"
    other = dev_signer(project) or create_dev_key(project, "Other <other@example.com>")
    signer = release_signer(project) if signed else other
    with project.tmp_dir("release") as work:
        (work / "repomd.xml").write_text(str(commit))
        files = trees.upload_tree(storage, latest, work, ["repomd.xml"], signer=signer)
        if not interrupted:
            (work / INPUTS).write_text(inputs or SnapshotInputs(keys={}, files=files, commit=commit).model_dump_json())
            trees.upload_tree(storage, inputs_tree(latest), work, [INPUTS], signer=signer)
    # a new command
    trees.forget()
    buildid.forget()


def maintenance(root: Path, name: str, *args: str, kind: str = "maint") -> None:
    """Start the maintenance branch maint/<name>, or the branch of another `kind`, with `args`, and check it out."""
    code, output = xcraft("branch", kind, name, *args)
    assert code == 0, output
    git(root, "checkout", "-q", f"{kind}/{name}")


def released_fix(root: Path) -> tuple[str, str]:
    """Make master A, the maintenance branch maint/9.0 from it, and its fix of trivial, released: return A and the
    release.
    """
    commit_base(root, fetched=True)
    a = git(root, "rev-parse", "HEAD")
    maintenance(root, "9.0", "--at", a)
    edit(root, "fix", top=False)
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "fix")
    git(root, "update-ref", "refs/remotes/origin/maint/9.0", "HEAD")
    release = git(root, "rev-parse", "HEAD")
    publish(release)
    return a, release


def merge(root: Path, commit: str) -> None:
    """Merge `commit` into the checkout, without committing: xcraft.builds in conflict when both changed it, which
    xcraft build --ids resolves, and xcraft.toml keeping the declaration of the checkout.
    """
    merging = ["git", "merge", "-q", "--no-ff", "--no-commit", "-X", "ours", commit]
    subprocess.run(merging, check=False, cwd=root, capture_output=True)


def back_to_master(root: Path, commit: str) -> None:
    """Merge `commit` on a branch of master, without committing, removing the declaration of its line."""
    git(root, "checkout", "-q", "-B", "back", "master")
    merge(root, commit)
    undeclare(root)


def push(monkeypatch: pytest.MonkeyPatch, branch: str, previous: str) -> None:
    """Set the variables of CI checking a push to `branch`, which was at `previous`."""
    for name, value in (("GITHUB_REF_TYPE", "branch"), ("GITHUB_REF_NAME", branch), ("XCRAFT_PREVIOUS", previous)):
        monkeypatch.setenv(name, value)


def should_adopt_the_released_builds_only_from_the_release_master_merges(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, release = released_fix(root)
    # an unreleased fix after it: the released builds it keeps, master's numbers for the others, even once the branch
    # of the release is deleted
    edit(root, "unreleased", name="with-deps")
    assert update() == {"trivial": "1.1", "with-deps": "1.2"}
    git(root, "commit", "-qam", "unreleased")
    unreleased = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "master")
    git(root, "branch", "-qD", "maint/9.0")
    git(root, "update-ref", "-d", "refs/remotes/origin/maint/9.0")
    back_to_master(root, unreleased)
    assert update() == {"trivial": "1.1", "with-deps": 2}
    builds = buildid.read(Project.find())
    assert builds["trivial"].key == git(root, "show", f"{release}:xcraft.builds").split('trivial.key = "')[1][:64]
    git(root, "commit", "-qam", "back to master")
    # through the branch merging it: in the pull request, checked again against the release
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--no-ff", "--no-commit", "back")
    monkeypatch.setenv("GITHUB_BASE_REF", "master")
    locked()
    git(root, "commit", "-qm", "merge back")
    monkeypatch.delenv("GITHUB_BASE_REF")
    # and in the push, against the current release again: another one since, of the fix it merged, refuses it
    push(monkeypatch, "master", git(root, "rev-parse", "HEAD^"))
    locked()
    publish(unreleased)
    with pytest.raises(
        buildid.LockedBuildIdError, match="These build IDs would change, but --locked prevents updates: with-d"
    ):
        locked()
    for name in ("GITHUB_REF_TYPE", "GITHUB_REF_NAME", "XCRAFT_PREVIOUS"):
        monkeypatch.delenv(name)
    # merged: master's own builds, which a newer release doesn't change, without reading it
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    publish(release, signed=False)
    edit(root, "after", name="with-deps")
    assert update() == {"trivial": "1.1", "with-deps": 3}


def should_keep_the_higher_numbers_of_master_and_adopt_the_same_builds_only(root: Path) -> None:
    _, release = released_fix(root)
    # master built with-deps meanwhile: its numbers win, trivial is the release's build
    git(root, "checkout", "-q", "master")
    edit(root, "master", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "commit", "-qam", "master")
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    back_to_master(root, release)
    assert update() == {"trivial": "1.1", "with-deps": 3}
    # trivial changed again by the merge: master's number after the release's
    edit(root, "changed by the merge")
    assert update() == {"trivial": 2, "with-deps": 3}
    # never with what the merge says the release is
    for storage in (None, "dev"):
        stable(root, storage)
        with pytest.raises(
            buildid.BuildIdError, match=r"it changes \[publish.stable\], the release, or the remote stor"
        ):
            update()


def should_number_the_released_fixes_of_a_project_without_a_stable_stage_as_its_own(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stable(root, None)
    commit_base(root, fetched=True)
    a = git(root, "rev-parse", "HEAD")
    # nothing published, nothing read
    maintenance(root, "9.0", "--at", a)
    edit(root, "fix", top=False)
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "fix")
    push(monkeypatch, "maint/9.0", "0" * 40)
    locked()
    for name in ("GITHUB_REF_TYPE", "GITHUB_REF_NAME", "XCRAFT_PREVIOUS"):
        monkeypatch.delenv(name)
    back_to_master(root, "maint/9.0")
    assert update() == {"trivial": 2, "with-deps": 2}


def should_keep_the_numbers_of_the_release_of_a_package_master_removed(root: Path) -> None:
    _, release = released_fix(root)
    git(root, "checkout", "-q", "master")
    git(root, "rm", "-qr", "base/with-deps")
    assert update() == {"trivial": 1}
    git(root, "commit", "-qam", "remove with-deps")
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    back_to_master(root, release)
    assert update() == {"trivial": "1.1"}
    assert load_builds(Project.find()).history["with-deps"] == {"1.0-1": "1.1"}


def should_refuse_to_adopt_a_release_that_cant_be_verified(root: Path) -> None:
    _, release = released_fix(root)
    # the stable stage unreachable: an ordinary change reads nothing, merging the release fails
    git(root, "checkout", "-q", "master")
    stable(root, "nowhere")
    git(root, "commit", "-qam", "unreachable")
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    edit(root, "offline", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": 2}
    git(root, "checkout", "-q", "-f", "master")
    back_to_master(root, release)
    with pytest.raises(
        buildid.BuildIdError, match=r"merges the work of another line, but the release, .* can't be veri"
    ):
        update()
    git(root, "reset", "-q", "--hard")
    git(root, "checkout", "-q", "master")
    git(root, "reset", "-q", "--hard", "HEAD^")
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    # interrupted, of a checkout with changes, a ref or a short commit ID, malformed, unsigned, or not fetched
    back_to_master(root, release)
    for published, error in (
        (partial(publish, "1" * 40, interrupted=True), "was interrupted, .*: publish the stage again to complete it"),
        (partial(publish, f"{release}-dirty"), "was published from a checkout with changes"),
        (partial(publish, "maint/9.0"), "record 'maint/9.0' as its commit, which isn't a full commit ID"),
        (partial(publish, release[:12]), "which isn't a full commit ID"),
        (partial(publish, release, inputs="{}"), "the signed inputs of .* are missing or malformed"),
        (
            partial(publish, release, signed=False),
            "no published snapshot in .* has inputs signed by a key of remote.main",
        ),
    ):
        published()
        with pytest.raises(buildid.BuildIdError, match=error):
            update()
    publish("2" * 40)
    with pytest.raises(branches.BranchError, match=r"the commit of the release in .*, isn't fetched"):
        update()
    publish(release)
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}


def should_number_a_fix_after_the_release_of_a_concurrent_one(root: Path) -> None:
    commit_base(root, fetched=True)
    a = git(root, "rev-parse", "HEAD")
    publish(a)
    # two fixes from the release, of the same number
    maintenance(root, "xsa-1")
    edit(root, "fix 1", top=False)
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "fix 1")
    git(root, "checkout", "-q", "master")
    maintenance(root, "xsa-2")
    assert git(root, "rev-parse", "HEAD^") == a
    edit(root, "fix 2")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "fix 2")
    # the first released: the second merges it before its final tests, keeping its own trivial, which isn't the
    # released one: the number of the release is its build's
    publish(git(root, "rev-parse", "maint/xsa-1"))
    merge(root, "maint/xsa-1")
    git(root, "checkout", "HEAD", "--", "base/trivial")
    assert update() == {"trivial": "1.2", "with-deps": "1.2"}
    # nor the release once given another number: the next one
    git(root, "checkout", "maint/xsa-1", "--", "base/trivial")
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}


def should_adopt_the_release_of_master_on_a_maintenance_branch_merging_it(root: Path) -> None:
    commit_base(root, fetched=True)
    publish(git(root, "rev-parse", "HEAD"))
    maintenance(root, "xsa-1")
    git(root, "update-ref", "refs/remotes/origin/maint/xsa-1", "HEAD")
    # master released since, without the declaration of a line
    git(root, "checkout", "-q", "master")
    edit(root, "master")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "master")
    git(root, "update-ref", "refs/remotes/origin/master", "HEAD")
    publish(b := git(root, "rev-parse", "HEAD"))
    git(root, "checkout", "-q", "maint/xsa-1")
    merge(root, "master")
    assert update() == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "merge the release")
    git(root, "update-ref", "refs/remotes/origin/maint/xsa-1", "HEAD")
    # a change of the line reads nothing
    publish(b, signed=False)
    edit(root, "fix", name="with-deps")
    assert update() == {"trivial": 2, "with-deps": "2.1"}
    # the commits of an older branch of the same name do
    git(root, "checkout", "-q", "-f", "-B", "old", "maint/xsa-1")
    git(root, "branch", "-qD", "maint/xsa-1")
    git(root, "update-ref", "-d", "refs/remotes/origin/maint/xsa-1")
    publish(b)
    maintenance(root, "xsa-1")
    publish(b, signed=False)
    merge(root, "old")
    with pytest.raises(buildid.BuildIdError, match="merges the work of another line, but the release"):
        update()


def should_check_that_the_pushes_of_maintenance_branches_have_the_release(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, release = released_fix(root)
    # a new branch from another commit than the release, claiming its builds
    git(root, "checkout", "-q", "master")
    maintenance(root, "stale", "--at", a)
    edit(root, "stale", name="with-deps")
    assert update() == {"trivial": 1, "with-deps": "1.1"}
    git(root, "commit", "-qam", "stale")
    push(monkeypatch, "maint/stale", "0" * 40)
    with pytest.raises(buildid.BuildIdError, match=f"maint/stale is a new branch starting from {a[:12]}, but the rel"):
        locked()
    # pushed again without it, then merging it: in the push only, before its final builds
    push(monkeypatch, "maint/stale", git(root, "rev-parse", "HEAD^"))
    with pytest.raises(buildid.BuildIdError, match=f"doesn't merge {release[:12]}, the release"):
        locked()
    monkeypatch.setenv("GITHUB_BASE_REF", "maint/stale")
    git(root, "update-ref", "refs/remotes/origin/maint/stale", "HEAD^")
    locked()
    monkeypatch.delenv("GITHUB_BASE_REF")
    before = git(root, "rev-parse", "HEAD")
    merge(root, release)
    assert update() == {"trivial": "1.1", "with-deps": "1.2"}
    git(root, "commit", "-qam", "merge the release")
    push(monkeypatch, "maint/stale", before)
    locked()
    # a new branch from the release
    git(root, "checkout", "-q", "master")
    maintenance(root, "fresh")
    edit(root, "fresh", name="with-deps")
    assert update() == {"trivial": "1.1", "with-deps": "1.2"}
    git(root, "commit", "-qam", "fresh")
    push(monkeypatch, "maint/fresh", "0" * 40)
    locked()
    # the lift of an embargo keeps the builds tested in private, whatever the release is now
    git(root, "checkout", "-q", "master")
    maintenance(root, "xsa-9", kind="embargo")
    edit(root, "embargoed", name="with-deps")
    update()
    git(root, "commit", "-qam", "embargoed")
    config = root / "xcraft.toml"
    config.write_text(config.read_text().replace('embargo = "xsa-9"', 'maintenance = "xsa-9"'))
    git(root, "commit", "-qam", "lift")
    git(root, "branch", "maint/xsa-9")
    publish(release, signed=False)
    push(monkeypatch, "maint/xsa-9", "0" * 40)
    locked()


def should_number_a_maintenance_branch_made_again_from_the_release_of_the_deleted_one(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, release = released_fix(root)
    git(root, "checkout", "-q", "master")
    git(root, "branch", "-qD", "maint/9.0")
    git(root, "update-ref", "-d", "refs/remotes/origin/maint/9.0")
    maintenance(root, "9.0")
    # the release declares the line already
    assert git(root, "rev-parse", "HEAD^") == release
    assert git(root, "diff", "HEAD^", "HEAD") == ""
    edit(root, "again")
    edit(root, "again", name="with-deps")
    assert update() == {"trivial": "1.2", "with-deps": "1.2"}
    git(root, "commit", "-qam", "again")
    made = git(root, "rev-parse", "HEAD")
    push(monkeypatch, "maint/9.0", "0" * 40)
    locked()
    assert (base := buildid.base(Project.find()))
    assert base.commits == (release,)
    # the same in the pre-push hook, for a branch origin doesn't have
    for name in ("GITHUB_REF_TYPE", "GITHUB_REF_NAME", "XCRAFT_PREVIOUS"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("PRE_COMMIT_REMOTE_BRANCH", "refs/heads/maint/9.0")
    locked()
    monkeypatch.delenv("PRE_COMMIT_REMOTE_BRANCH")
    # a pull request going to it reads nothing
    git(root, "update-ref", "refs/remotes/origin/maint/9.0", made)
    publish(release, signed=False)
    monkeypatch.setenv("GITHUB_BASE_REF", "maint/9.0")
    locked()
    monkeypatch.delenv("GITHUB_BASE_REF")
    publish(release)
    # refused from before the release, even merging it, and from a later commit, under another name
    git(root, "update-ref", "-d", "refs/remotes/origin/maint/9.0")
    git(root, "checkout", "-q", "master")
    git(root, "branch", "-qD", "maint/9.0")
    maintenance(root, "9.0", "--at", a)
    edit(root, "stale", name="with-deps")
    git(root, "commit", "-qam", "stale")
    merge(root, release)
    update()
    git(root, "commit", "-qam", "merge the release")
    push(monkeypatch, "maint/9.0", "0" * 40)
    with pytest.raises(buildid.BuildIdError, match=f"maint/9.0 is a new branch starting from {a[:12]}, but the rel"):
        locked()
    push(monkeypatch, "", "")
    maintenance(root, "later", "--at", made)
    push(monkeypatch, "maint/later", "0" * 40)
    with pytest.raises(buildid.BuildIdError, match=f"maint/later is a new branch starting from {made[:12]}, but the r"):
        locked()


def should_start_the_maintenance_branches_from_the_stable_stage(root: Path) -> None:
    _, release = released_fix(root)
    git(root, "checkout", "-q", "master")
    code, output = xcraft("branch", "maint", "9.1")
    assert code == 0, output
    assert git(root, "rev-parse", "maint/9.1^") == release
    # never from a ref, nor an unsigned release, which --at doesn't stand for
    for published, error in (
        (partial(publish, "master"), "which isn't a full commit ID"),
        (partial(publish, "3" * 40, signed=False), "has inputs signed by a key of remote.main"),
    ):
        published()
        code, output = xcraft("branch", "maint", "9.2")
        assert code == 1
        assert error in " ".join(output.split())
        assert "--at" not in output
    publish("3" * 40)
    code, output = xcraft("branch", "maint", "9.2")
    assert code == 1
    assert "Retrieve the commit with git fetch" in " ".join(output.split())
    # one published before the commits were recorded: its commit given
    publish(None)
    code, output = xcraft("branch", "maint", "9.2")
    assert code == 1
    assert "its commit is unknown. Specify the release commit with --at" in " ".join(output.split())
    # a stable stage is one without withdrawals
    config = root / "xcraft.toml"
    config.write_text(config.read_text().replace("withdrawals = false", "withdrawals = true"))
    code, output = xcraft("branch", "maint", "9.2")
    assert code == 1
    assert "set withdrawals = false" in " ".join(output.split())


def should_check_a_new_maintenance_branch_with_the_settings_of_master(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    released_fix(root)
    # from a commit of a topic branch without a stable stage
    git(root, "checkout", "-q", "-b", "topic", "master")
    stable(root, None)
    git(root, "commit", "-qam", "unstable")
    maintenance(root, "stale", "--at", git(root, "rev-parse", "HEAD"))
    edit(root, "stale", name="with-deps")
    update()
    git(root, "commit", "-qam", "stale")
    push(monkeypatch, "maint/stale", "0" * 40)
    with pytest.raises(buildid.BuildIdError, match=r"it changes \[publish.stable\], the release, .* from [0-9a-f]{12}"):
        locked()
    # nor naming the topic branch the main one, which only CI or the hook choose
    config = root / "xcraft.toml"
    text = config.read_text()
    config.write_text(f'main_branch = "topic"\n{text}')
    git(root, "update-ref", "refs/remotes/origin/topic", "topic")
    with pytest.raises(
        buildid.BuildIdError, match=r"the main branch is master, .* names master, and the checkout topic"
    ):
        locked()
    monkeypatch.setenv("XCRAFT_MAIN_BRANCH", "topic")
    with pytest.raises(
        buildid.BuildIdError, match=r"the main branch is topic, .* names master, and the checkout topic"
    ):
        locked()
    monkeypatch.delenv("XCRAFT_MAIN_BRANCH")
    config.write_text(text)
    # master not fetched
    git(root, "update-ref", "-d", "refs/remotes/origin/master")
    git(root, "branch", "-q", "-D", "master")
    stable(root)
    with pytest.raises(
        buildid.BuildIdError, match="master, whose settings tell the release it starts from, isn't fetched"
    ):
        locked()


def should_check_that_the_rewrites_of_maintenance_branches_have_the_release(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, release = released_fix(root)
    git(root, "checkout", "-q", "master")
    maintenance(root, "waiting", "--at", a)
    git(root, "commit", "-q", "--allow-empty", "-m", "old")
    old = git(root, "rev-parse", "HEAD")
    git(root, "reset", "-q", "--hard", "HEAD^")
    git(root, "commit", "-q", "--allow-empty", "-m", "new")
    git(root, "update-ref", "refs/remotes/origin/maint/waiting", "HEAD")
    push(monkeypatch, "maint/waiting", old)
    with pytest.raises(buildid.BuildIdError, match=f"doesn't merge {release[:12]}, the release"):
        locked()
    # merging it, with its builds, which the rewrite may keep
    merge(root, release)
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "merge the release")
    git(root, "update-ref", "refs/remotes/origin/maint/waiting", "HEAD")
    locked()
    # which number the release has, as the branch rewritten would
    builds = root / "xcraft.builds"
    builds.write_text(builds.read_text().replace(load_builds(Project.find()).ids["trivial"].key, "0" * 64))
    with pytest.raises(
        buildid.LockedBuildIdError, match="These build IDs would change, but --locked prevents updates: trivial"
    ):
        locked()


def should_reuse_a_build_of_the_release_only_for_its_package(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a, _ = released_fix(root)
    edit(root, "with-deps fixed", name="with-deps")
    assert update() == {"trivial": "1.1", "with-deps": "1.2"}
    git(root, "commit", "-qam", "release")
    release = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/maint/9.0", release)
    publish(release)
    git(root, "checkout", "-q", "master")
    maintenance(root, "waiting", "--at", a)
    declared = git(root, "rev-parse", "HEAD")
    git(root, "commit", "-q", "--allow-empty", "-m", "old")
    old = git(root, "rev-parse", "HEAD")
    git(root, "reset", "-q", "--hard", declared)
    merge(root, release)
    edit(root, "waiting", top=False)
    # with-deps of the release, and then of the branch before, which the build of the release isn't of
    for commit, reusable in ((release, True), (declared, False)):
        git(root, "checkout", commit, "--", "base/with-deps")
        assert update() == {"trivial": "1.2", "with-deps": "1.3"}
        project = Project.find()
        builds = load_builds(project)
        built = parse_builds(git(root, "show", f"{release}:xcraft.builds")).ids["with-deps"]
        reused = {"accepts": builds.ids["with-deps"].key, "reused": "manual"}
        builds.ids["with-deps"] = built.model_copy(update=reused)
        save_builds(project, builds)
        git(root, "commit", "-qam", "reuse")
        git(root, "update-ref", "refs/remotes/origin/maint/waiting", "HEAD")
        # rewriting the branch, or not
        for previous in (old, declared):
            push(monkeypatch, "maint/waiting", previous)
            if reusable:
                locked()
                continue
            with pytest.raises(buildid.BuildIdError, match="with-deps"):
                locked()
        for name in ("GITHUB_REF_TYPE", "GITHUB_REF_NAME", "XCRAFT_PREVIOUS"):
            monkeypatch.delenv(name)
        git(root, "update-ref", "refs/remotes/origin/maint/waiting", declared)


def should_refuse_a_rewrite_keeping_a_build_the_release_superseded(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a, release = released_fix(root)
    git(root, "checkout", "-q", "master")
    maintenance(root, "waiting", "--at", a)
    declared = git(root, "rev-parse", "HEAD")
    edit(root, "waiting", top=False)
    assert update() == {"trivial": "1.1", "with-deps": "1.1"}
    git(root, "commit", "-qam", "old")
    old = git(root, "rev-parse", "HEAD")
    # replaced by a merge of the release keeping the builds of old, which have the numbers of the release's
    git(root, "reset", "-q", "--hard", declared)
    git(root, "merge", "-q", "--no-ff", "--no-commit", "-s", "ours", release)
    git(root, "checkout", old, "--", ".")
    git(root, "commit", "-qam", "replacement")
    git(root, "update-ref", "refs/remotes/origin/maint/waiting", "HEAD")
    push(monkeypatch, "maint/waiting", old)
    with pytest.raises(
        buildid.LockedBuildIdError, match="These build IDs would change, but --locked prevents updates: trivial"
    ):
        locked()
    # the builds of the release
    git(root, "checkout", release, "--", "base", "xcraft.builds")
    git(root, "commit", "-q", "--amend", "-am", "replacement")
    git(root, "update-ref", "refs/remotes/origin/maint/waiting", "HEAD")
    locked()
    # or new builds of old's sources, numbered after the release
    git(root, "checkout", old, "--", "base", "xcraft.builds")
    for name in ("GITHUB_REF_TYPE", "GITHUB_REF_NAME", "XCRAFT_PREVIOUS"):
        monkeypatch.delenv(name)
    git(root, "update-ref", "refs/remotes/origin/maint/waiting", declared)
    assert update() == {"trivial": "1.2", "with-deps": "1.2"}
    git(root, "commit", "-q", "--amend", "-am", "replacement")
    git(root, "update-ref", "refs/remotes/origin/maint/waiting", "HEAD")
    push(monkeypatch, "maint/waiting", old)
    locked()
