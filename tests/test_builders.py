"""The builders: the builds of an architecture made on a remote host of it, over SSH."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from tests import ARCH, TOML, cache_image, commit_base, copy_project, edit, git, needs_gpg, xcraft
from xcraft.buildenv.lock import load_lock
from xcraft.builds import buildid
from xcraft.builds.cache import cache_keys, cached_build
from xcraft.distribution.iso import iso_name
from xcraft.machines import builders
from xcraft.project import Project
from xcraft.signing import create_dev_key


def should_take_the_builders_of_the_config_overridden_by_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("XCRAFT_BUILDERS", raising=False)
    assert builders.builders() == {}
    (tmp_path / "xcraft").mkdir()
    (tmp_path / "xcraft/config.toml").write_text('[builders]\naarch64 = "ssh://arm64.example"\nx86_64_v2 = "x86"\n')
    assert builders.builders() == {"aarch64": "ssh://arm64.example", "x86_64_v2": "x86"}
    # overridden by the environment, none for an empty host
    monkeypatch.setenv("XCRAFT_BUILDERS", "x86_64_v2=,aarch64=h")
    assert builders.builders() == {"aarch64": "h"}
    monkeypatch.setenv("XCRAFT_BUILDERS", "aarch64")
    with pytest.raises(ValueError, match="Invalid XCRAFT_BUILDERS entry: aarch64"):
        builders.builders()


def should_build_on_the_builder_of_the_architecture_with_this_xcraft(
    root: Path, builder: Path, build_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(builders, "LOW_SPACE", 2**60)  # short of space, which the builds warn of
    # the builder having the caches of the build environment already, like after its first build
    copy = builder / builders.ROOT / Project.find().id
    copy_project(copy, build_environment)
    (copy / "base/trivial/trivial.spec").unlink()  # the copy brings it, as the rest of the checkout
    # the log of an earlier build there, older than the one here, like of another architecture
    (root / ".xcraft/logs").mkdir(parents=True, exist_ok=True)
    (root / ".xcraft/logs/with-deps.log").write_text("here")
    (copy / ".xcraft/logs").mkdir(parents=True, exist_ok=True)
    (copy / ".xcraft/logs/with-deps.log").write_text("there, before")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    output = " ".join(output.split())
    assert re.search(r"the builder h has [0-9.]+ GiB free in its home: a large build may fill it", output), output
    assert (root / ".xcraft/logs/with-deps.log").read_text() == "here"
    assert (copy / "base/trivial/trivial.spec").read_text() == (root / "base/trivial/trivial.spec").read_text()
    # run from a wheel of this xcraft, a development version, with the files of the build environment
    wheels = list(builder.glob(f"{builders.ROOT}/wheels/*/*.whl"))
    assert len(wheels) == 1, wheels
    assert "xcraft/buildenv/scripts/build.sh" in zipfile.ZipFile(wheels[0]).namelist()
    # built there, cached here, under its key, with its log
    project = Project.find()
    assert cached_build(project, "trivial", cache_keys(project)["trivial"]).exists()
    assert (root / ".xcraft/logs/trivial.log").exists()
    code, output = xcraft("status", "--full", "trivial")
    assert code == 0, output
    assert " ready" in output
    # edited, of the same size and time
    spec = root / "base/trivial/trivial.spec"
    stat = spec.stat()
    spec.write_text(spec.read_text().replace("Version: 1.0", "Version: 1.1"))
    os.utime(spec, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert "Version: 1.1" in (copy / "base/trivial/trivial.spec").read_text()
    project = Project.find()
    assert cached_build(project, "trivial", cache_keys(project)["trivial"]).exists()
    # what it locked and recorded comes back together
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["bc"]\n')
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert "bc" in load_lock(Project.find()).binaries[ARCH]
    code, output = xcraft("build", "--ids", "--locked")
    assert code == 0, output
    # a dry run brings nothing back
    (copy / "xcraft.builds").write_text((builds := (root / "xcraft.builds").read_text()) + "# changed there\n")
    (root / "base/trivial/trivial.spec").write_text(f"# changed\n{(root / 'base/trivial/trivial.spec').read_text()}")
    code, output = xcraft("build", "trivial", "--dry-run")
    assert code == 0, output
    assert (root / "xcraft.builds").read_text() == builds


def should_clean_the_builders_too(
    root: Path, builder: Path, build_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(builders, "LOW_SPACE", 2**60)  # which a cleanup does not warn of
    copy = builder / builders.ROOT / Project.find().id
    copy_project(copy, build_environment)
    (left := copy / ".xcraft/tmp/left").mkdir(parents=True)
    (here := root / ".xcraft/tmp/here").mkdir(parents=True)
    (stale := copy / "stale").write_text("not in the checkout")
    # a macro changed here only, which changes the recipe of the builds here, not there
    toml = root / "xcraft.toml"
    toml.write_text(toml.read_text().replace(".xcpng8.99", ".xcpng8.98"))
    assert xcraft("clean", "--reset", "--keep-days", "3")[0] == 2
    code, output = xcraft("clean", "--dry-run", "--keep-days", "0")
    assert code == 0, output
    assert f"Builder h ({ARCH})" in output
    assert "Could not clean builder" not in output, output
    assert left.exists()
    assert here.exists()
    # the copy not synced by a dry run, which changes nothing
    assert stale.exists()
    # kept while recent
    assert xcraft("clean")[0] == 0
    assert left.exists()
    assert here.exists()
    code, output = xcraft("clean", "--local", "--keep-days", "0")
    assert code == 0, output
    assert "Builder" not in output
    assert left.exists()
    assert not here.exists()
    code, output = xcraft("clean", "--keep-days", "0")
    assert code == 0, output
    assert "free in its home" not in output
    assert not left.exists()
    assert not stale.exists()


def should_make_room_on_a_full_builder_to_clean_it(
    root: Path, builder: Path, build_environment: Path, tmp_path: Path
) -> None:
    copy = builder / builders.ROOT / Project.find().id
    copy_project(copy, build_environment)
    state = copy / ".xcraft"
    trees = [state / "build/oldest", state / "ccache/old", state / "build/recent"]
    for age, tree in zip((3, 2, 1), trees, strict=True):
        tree.mkdir(parents=True)
        os.utime(tree, (used := time.time() - age * 3600, used))
    # full until the two oldest are removed: nothing can be copied before
    full = f'[ -e "{trees[0]}" ] || [ -e "{trees[1]}" ]'
    tools = tmp_path / "tools"
    (tools / "df").write_text(f"#!/bin/sh\nfree=99999999; if {full}; then free=0; fi\necho; echo a b c $free\n")
    (tools / "df").chmod(0o755)
    rsync = (tools / "rsync").read_text().removeprefix("#!/bin/sh\n")
    (tools / "rsync").write_text(f"#!/bin/sh\nif {full}; then echo 'No space left on device' >&2; exit 11; fi\n{rsync}")
    code, output = xcraft("clean")
    assert code == 0, output
    output = " ".join(output.split())
    assert "Removed first, to clean it: .xcraft/build/oldest, .xcraft/ccache/old" in output
    assert "Could not clean builder" not in output
    assert [tree.exists() for tree in trees] == [False, False, True]
    # what a cleanup can't make room for is told by the error, not by the command failing
    (tools / "rsync").write_text("#!/bin/sh\necho 'No space left on device' >&2; exit 11\n")
    output = " ".join(xcraft("clean")[1].split())
    assert "Could not clean builder h: No space left on device" in output


def should_clean_here_when_a_builder_is_out_of_reach(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XCRAFT_BUILDERS", f"{os.environ['XCRAFT_BUILDERS']},{ARCH}=unreachable.invalid")
    (here := root / ".xcraft/tmp/here").mkdir(parents=True)
    code, output = xcraft("clean", "--keep-days", "0")
    assert code == 0, output
    assert "Could not clean builder unreachable.invalid" in " ".join(output.split())
    assert not here.exists()


def should_refuse_on_the_builder_the_lock_changes_locked_forbids(
    root: Path, builder: Path, build_environment: Path
) -> None:
    copy_project(builder / builders.ROOT / Project.find().id, build_environment)
    assert xcraft("build", "--ids")[0] == 0
    # bc to lock
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["bc"]\n')
    files = {path: path.read_text() for path in (root / "xcraft.lock", root / "xcraft.builds")}
    for options in ([], ["--dry-run"]):
        code, output = xcraft("build", "trivial", "--locked", *options)
        assert code == 1, output
        assert {path: path.read_text() for path in files} == files


def should_bring_back_from_the_builder_whole_builds_and_the_checked_ones(
    root: Path, builder: Path, build_environment: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Project.find()
    copy = builder / builders.ROOT / project.id
    copy_project(copy, build_environment)

    def made(where: Path, name: str, *, checked: bool) -> Path:
        """Make a build of `name` cached in the project `where`."""
        (build := where / f".xcraft/cache/builds/KEY/{ARCH}/{name}/key").mkdir(parents=True)
        (build / "made").write_text(str(where))
        if not checked:
            (build / "nocheck").touch()
        return build

    kept, replaced = made(root, "kept", checked=True), made(root, "replaced", checked=False)
    made(copy, "kept", checked=False)
    made(copy, "replaced", checked=True)
    made(copy, "missing", checked=False)
    # the connection lost while the builds come back: none is there in part
    (tools := tmp_path / "lost").mkdir()
    (tools / "rsync").write_text(
        f'#!/bin/sh\ncase "$*" in *files-from*) {tmp_path}/tools/rsync "$@" && find "$(eval echo \\${{$#}})" -name made'
        f' -delete; exit 12;; esac\nexec {tmp_path}/tools/rsync "$@"\n'
    )
    (tools / "rsync").chmod(0o755)
    with monkeypatch.context() as lost:
        lost.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        code, output = xcraft("build", "trivial")
    assert code == 1, output
    assert not (missing := root / f".xcraft/cache/builds/KEY/{ARCH}/missing/key").exists()
    # then all of them, but those not to replace checked ones
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert {b.parent.name: (b / "made").read_text() for b in (kept, replaced, missing)} == {
        "kept": str(root),
        "replaced": str(copy),
        "missing": str(copy),
    }
    assert [(b / "nocheck").exists() for b in (kept, replaced, missing)] == [False, False, True]


def should_send_the_builder_the_development_builds_and_the_source_archives_it_lacks(
    root: Path, builder: Path, build_environment: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XCRAFT_DEV_COUNTER", "867")  # of the builds there too
    # development builds, which the remote storage never has
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed")
    copy = builder / builders.ROOT / Project.find().id
    copy_project(copy, build_environment)
    # an archive of trivial cached here, like one of git LFS, which the remote storage does not have
    archive = b"an archive"
    digest = hashlib.sha256(archive).hexdigest()
    (root / f".xcraft/cache/sources/{digest}").mkdir(parents=True)
    (root / f".xcraft/cache/sources/{digest}/trivial-1.0.tar.gz").write_bytes(archive)
    (root / "base/trivial/sources").write_text(f"{digest}  trivial-1.0.tar.gz\n")
    code, output = xcraft("build", "trivial", "--local")
    assert code == 0, output
    # with-deps, built against trivial there, which the builder takes from here, rather than build it again
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    project = Project.find()
    keys = json.loads(xcraft("keys", "--dev", "dev")[1])["keys"]
    assert keys["trivial"].endswith("~867.dev")
    assert (copy / cached_build(project, "trivial", keys["trivial"]).relative_to(root)).is_dir()
    assert not (copy / ".xcraft/logs/trivial.log").exists()
    assert (copy / f".xcraft/cache/sources/{digest}/trivial-1.0.tar.gz").read_bytes() == archive
    assert not list((copy / ".xcraft/cache/incoming").iterdir())
    assert cached_build(project, "with-deps", keys["with-deps"]).exists()


@needs_gpg
def should_make_the_iso_on_the_builder_of_the_architecture(
    root: Path, builder: Path, build_environment: Path, tmp_path: Path
) -> None:
    project = Project.find()
    signer = create_dev_key(project, "Developer")
    image = tmp_path / "test.iso"
    image.write_bytes(b"ISO made on the builder")
    # cached there, as its xcraft iso made it
    tree = cache_image(project, image, signer=signer, keep=True)
    copy = builder / builders.ROOT / project.id
    copy_project(copy, build_environment)
    (there := copy / ".xcraft/cache/isos" / project.arch).mkdir(parents=True)
    shutil.move(tree, there / tree.name)
    code, output = xcraft("iso")
    assert code == 0, output
    assert (tree / "image.iso").read_bytes() == image.read_bytes()
    assert (
        root / ".xcraft/iso" / iso_name(project, netinstall=False, signer=signer)
    ).read_bytes() == image.read_bytes()
    # of the developer's key only, like the builds there
    code, output = xcraft("iso", "--final")
    assert code == 2, output
    assert "Add --local to use --final or --key." in " ".join(output.replace("│", " ").split())


def should_run_a_wheel_of_an_xcraft_installed_from_a_local_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # like by uv tool run --from git+file://..., which the builder cannot reach: a wheel of that commit
    repo = Path(builders.__file__).resolve().parents[2]
    commit = git(repo, "rev-parse", "HEAD").strip()

    class Installed:
        version = "0.1.0"

        @staticmethod
        def read_text(name: str) -> str:
            assert name == "direct_url.json"
            return json.dumps({"url": f"file://{repo}", "vcs_info": {"vcs": "git", "commit_id": commit}})

    monkeypatch.setattr(builders.importlib.metadata, "distribution", lambda _: Installed)
    wheel = builders._source(tmp_path)
    assert isinstance(wheel, Path)
    assert "xcraft/__main__.py" in zipfile.ZipFile(wheel).namelist()
    # but the repositories the builder reaches, by their URL
    remote = "https://github.com/glehmann/xcraft"
    monkeypatch.setattr(
        Installed, "read_text", staticmethod(lambda _: json.dumps({"url": remote, "vcs_info": {"commit_id": commit}}))
    )
    assert builders._source(tmp_path / "other") == f"git+{remote}@{commit}"
    # and of the directory of a local one, not editable, rather than its version, which PyPI lacks
    monkeypatch.setattr(
        Installed, "read_text", staticmethod(lambda _: json.dumps({"url": f"file://{repo}", "dir_info": {}}))
    )
    wheel = builders._source(tmp_path / "dir")
    assert isinstance(wheel, Path)
    assert "xcraft/__main__.py" in zipfile.ZipFile(wheel).namelist()


def should_number_the_builds_of_a_worktree_on_the_builder_against_the_main_branch(
    root: Path, builder: Path, build_environment: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a worktree, like a workspace of jj, whose .git is a file naming its directory in the repository
    commit_base(root)
    worktree = tmp_path / "worktree"
    git(root, "worktree", "add", "-q", "-b", "feature", str(worktree))
    # relative, like jj's: which the copy on the builder does not resolve
    gitdir = Path((worktree / ".git").read_text().removeprefix("gitdir: ").strip())
    (worktree / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, worktree)}\n")
    shutil.copytree(root / ".xcraft", worktree / ".xcraft", dirs_exist_ok=True)  # its caches
    monkeypatch.setenv("XCRAFT_PROJECT", str(worktree))
    edit(worktree, "changed")
    # the files git ignores left behind, but its exceptions, and those it tracks all the same
    (trivial := worktree / "base/trivial").joinpath(".gitignore").write_text("*.orig\n!kept.orig\n")
    for name in ("kept.orig", "tracked.orig", "ignored.orig"):
        (trivial / name).write_text(name)
    git(worktree, "add", "-f", "base/trivial/tracked.orig")
    copy = builder / builders.ROOT / Project.find().id
    copy_project(copy, build_environment)
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    # the next number of the main branch's, rather than the first, as without its history
    assert buildid.read(Project.find())["trivial"].number == 2
    assert (copy / ".git").is_dir()
    assert sorted(p.name for p in (copy / "base/trivial").glob("*.orig")) == ["kept.orig", "tracked.orig"]
    # and deleted there once ignored
    (trivial / ".gitignore").write_text("*.orig\n")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert sorted(p.name for p in (copy / "base/trivial").glob("*.orig")) == ["tracked.orig"]


@pytest.mark.usefixtures("builder")
def should_open_the_shell_on_the_builder_of_the_architecture(
    root: Path, builder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the xcraft of the builder recording its shell, interactive, rather than opening it
    fake = tmp_path / "xcraft-there"
    fake.write_text(
        f'#!/bin/sh\nflock -n "$PWD.lock" true && echo "$1" >> {builder}/not-held\n'
        f'[ "$1" = shell ] && {{ echo "$PWD $*" > {builder}/shell; exit 0; }}\n'
        f'exec {sys.executable} -m xcraft "$@"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("XCRAFT_BUILDER_XCRAFT", str(fake))
    code, output = xcraft("shell", "trivial")
    assert code == 0, output
    # in the copy of the checkout there, for its build tree, which it keeps, not here
    copy = builder / builders.ROOT / Project.find().id
    assert (builder / "shell").read_text() == f"{copy} shell trivial --arch {ARCH} --local\n"
    assert (copy / "base/trivial/trivial.spec").exists()
    assert not (root / ".xcraft/build/trivial").exists()
    # the copy held from before it is made to the end of the shell, for the other commands not to change it
    assert not (builder / "not-held").exists()
    assert subprocess.run(["flock", "-n", f"{copy}.lock", "true"], check=False).returncode == 0


def should_show_the_builds_running_on_the_builder_of_the_architecture(root: Path, builder: Path) -> None:
    # the markers of a build there, held by its process
    markers = builder / builders.ROOT / Project.find().id / ".xcraft/build"
    markers.mkdir(parents=True)
    (markers / ".queue").write_text("with-deps")
    holders = [
        subprocess.Popen(["flock", "-o", str(markers / marker), "sleep", "60"]) for marker in ("trivial.turn", ".queue")
    ]
    try:
        for marker in ("trivial.turn", ".queue"):  # once held
            while subprocess.run(["flock", "-n", str(markers / marker), "true"], check=False).returncode == 0:
                time.sleep(0.05)
        code, output = xcraft("status", "--full")
        assert code == 0, output
        assert re.search(r"^trivial +\S+ +building *$", output, re.MULTILINE), output
        assert re.search(r"^with-deps +\S+ +queued 1/1 *$", output, re.MULTILINE), output
    finally:
        for holder in holders:
            holder.kill()
            holder.wait()
    # once done, nothing running there, as without a copy there
    code, output = xcraft("status", "--full")
    assert code == 0, output
    assert "building" not in output
    assert "queued" not in output
    # what its build made, which comes back once all are done, by the keys here
    project = Project.find()
    key = json.loads(xcraft("keys", "trivial")[1])["keys"]["trivial"]
    (builder / builders.ROOT / project.id / cached_build(project, "trivial", key).relative_to(root)).mkdir(parents=True)
    code, output = xcraft("status", "--full")
    assert code == 0, output
    assert re.search(r"^trivial +\S+ +built remotely *$", output, re.MULTILINE), output
    assert "\n1 built remotely, 1 missing\n" in output


@pytest.mark.usefixtures("root", "builder")
def should_show_the_status_here_when_the_builder_cannot_be_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUILDER_HOME", "/nonexistent")
    code, output = xcraft("status", "--full")
    assert code == 0, output
    assert "warning: Build availability on h is unknown" in output
    assert "2 missing" in output


def should_make_the_developer_key_for_the_builds_of_a_builder_only(root: Path) -> None:
    code, output = xcraft("build", "trivial", "--dry-run")
    assert code == 0, output
    assert not (root / ".xcraft/key").exists()


@pytest.mark.usefixtures("builder")
def should_make_the_final_builds_here_only() -> None:
    for command in ("build", "reproduce"):
        for option in (["--final"], ["--key", "A" * 40]):
            code, output = xcraft(command, "trivial", *option)
            assert code == 2, output
            assert "Add --local to use --final or --key." in " ".join(output.replace("│", " ").split())


def should_check_the_tools_of_the_builder_before_copying(
    builder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # git above all, without which its builds would be final ones
    lacking = tmp_path / "lacking"
    lacking.mkdir()
    for tool in ("rsync", "flock"):
        (lacking / tool).symlink_to(shutil.which(tool) or tool)
    monkeypatch.setenv("BUILDER_PATH", str(lacking))
    # an xcraft installed there, rather than uv, which the builders find in ~/.local/bin too, of this machine here
    monkeypatch.setenv("XCRAFT_BUILDER_XCRAFT", "xcraft")
    code, output = xcraft("build", "trivial")
    assert code == 1, output
    assert "the builder h lacks podman, gpg, git: install them there" in output
    assert not (builder / builders.ROOT).exists()


@pytest.mark.usefixtures("builder")
def should_refuse_a_builder_running_another_xcraft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # of another recipe of the builds, which would make builds of other keys: refused before building
    other = tmp_path / "other-xcraft"
    other.write_text('#!/bin/sh\necho \'{"recipe": "0123456789abcdef"}\'\n')
    other.chmod(0o755)
    monkeypatch.setenv("XCRAFT_BUILDER_XCRAFT", str(other))
    code, output = xcraft("build", "trivial")
    assert code == 1, output
    assert "Builder h: 0123456789ab. Install the same xcraft there." in output


def should_report_the_builders_and_what_they_lack_in_doctor(
    builder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert f"✓ builder of {ARCH}: h\n" in xcraft("doctor")[1]
    lacking = tmp_path / "lacking"
    lacking.mkdir()
    for tool in ("rsync", "flock"):
        (lacking / tool).symlink_to(shutil.which(tool) or tool)
    monkeypatch.setenv("BUILDER_PATH", str(lacking))
    monkeypatch.setenv("XCRAFT_BUILDER_XCRAFT", "xcraft")  # rather than uv, see the tools check
    code, output = xcraft("doctor")
    assert code == 1, output
    assert (
        f"✗ builder of {ARCH}: the builder h lacks podman, gpg, git: install them there, or run xcraft doctor --fix"
        in (" ".join(output.split()))
    )


def should_check_only_what_a_builder_needs_on_a_builder() -> None:
    output = xcraft("doctor", "--builder")[1]
    # neither the tools of the other commands, nor emulation
    assert [line.split()[1].rstrip(":") for line in output.splitlines()] == ["podman", "gpg", "git", "rsync", "flock"]


@pytest.mark.usefixtures("builder")
def should_provision_a_builder_by_the_doctor_of_this_xcraft_there(capfd: pytest.CaptureFixture[str]) -> None:
    builders.provision("h")
    assert "✓ flock: " in capfd.readouterr().out
