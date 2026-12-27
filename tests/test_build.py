"""Builds in the real build environment, on the fixture packages: their locks and pins, their recordings, the
snapshots, and the commands needing the image.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import pytest

from tests import (
    ARCH,
    REMOTE,
    TOML,
    TOYS,
    UPSTREAM,
    commit_base,
    copy_project,
    edit,
    git,
    needs_toyrun,
    needs_xtool,
    results,
    runner,
    streams,
    toypayloads,
    write_spec,
    xcraft,
)
from xcraft import process
from xcraft.__main__ import app
from xcraft.buildenv import container, localrepo, pinned, repodata, resolution
from xcraft.buildenv.buildlock import builds_path, load_builds, save_builds
from xcraft.buildenv.localrepo import LocalRepo
from xcraft.buildenv.lock import Recorded, load_lock, save_lock
from xcraft.buildenv.resolution import ISO_TOOLS, ResolutionError, iso_tools
from xcraft.builds import buildid, clean, progress, scheduler
from xcraft.builds.cache import BuildError
from xcraft.distribution.iso import _check_installed_tools, install_tools
from xcraft.distribution.publish import _check_installable
from xcraft.packaging.sources import write_manifest
from xcraft.process import freed_by
from xcraft.project import Project


def states() -> dict[str, str]:
    """Return the state of each package shown by xcraft status, before its count of each state and its hints."""
    lines = [line for line in xcraft("status", "--full")[1].splitlines() if not line.startswith("hint: ")]
    return {line.split()[0]: line.split()[2] for line in lines[:-1]}


def should_build_against_local_builds_and_cache_them(root: Path) -> None:
    assert states() == {"trivial": "missing", "with-deps": "missing"}
    # with-deps BuildRequires trivial, which only exists once built locally
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == [
        "✓ trivial built",
        "✓ with-deps built",
        "2 built",
    ]
    code, output = xcraft("build", "with-deps")
    assert code == 0
    assert output.splitlines() == ["2 cached"]  # nothing to do: no package shown
    assert xcraft("build", "with-deps", "--dry-run") == (0, "0 to build, 2 cached\n")
    assert list(root.glob(f".xcraft/cache/builds/*/{ARCH}/with-deps/*/RPMS/noarch/with-deps-1.0-*.noarch.rpm"))
    # as their manifests list them: a cached build which lost a package built again, not used by those of the others
    (lost,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*/RPMS/noarch/trivial-1.0-*.noarch.rpm")
    lost.unlink()
    # but kept by a dry run, which records what rpm generated in memory only
    (record,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/with-deps/*/rpm-deps.json")
    record.unlink()
    planned = xcraft("build", "with-deps", "--dry-run")[1].splitlines()[-1]
    assert (planned.split(",")[0], planned.split(", ")[-1]) == ("1 to build", "1 cached")
    assert lost.parent.is_dir()
    assert not record.exists()
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert (
        f"the packages of the cached build of trivial are not those of its manifest: RPMS/noarch/{lost.name}" in output
    )
    assert [line.split(" in ")[0] for line in results(output)] == ["✓ trivial built", "1 built, 1 cached"]
    assert lost.is_file()
    # or with packages of other bytes, which the builds check by their SHA-256: removed, built again before a build
    # against it
    package = lost.read_bytes()
    lost.write_bytes(bytes([package[0] ^ 1]) + package[1:])
    deps = root / "base/with-deps/with-deps.spec"
    deps.write_text(deps.read_text().replace('echo "with-deps"', 'echo "with-deps again"'))
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "trivial are not those of its manifest" in output
    assert "so the build is removed, to be fetched or built again" in " ".join(output.split())
    assert [line.split(" in ")[0] for line in results(output)] == ["✓ trivial built", "✓ with-deps built", "2 built"]
    deps.write_text(deps.read_text().replace('echo "with-deps again"', 'echo "with-deps"'))

    # a change in trivial changes the key of with-deps too
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello"', 'echo "hello again"'))
    assert states() == {"trivial": "outdated", "with-deps": "outdated"}
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert output.splitlines()[-1] == "2 built"
    assert states() == {"trivial": "ready", "with-deps": "ready"}
    # nor through a rich dependency, when trivial needs with-deps: dnf chooses another alternative
    deps = root / "base/with-deps/with-deps.spec"
    deps.write_text(deps.read_text().replace("BuildRequires: trivial", "BuildRequires: (trivial >= 1.0 or bash)"))
    spec.write_text(spec.read_text().replace("License:", "BuildRequires: with-deps\nLicense:"))
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == ["✓ with-deps built", "✓ trivial built", "2 built"]


def _timed(root: Path, name: str, requires: str = "", build: str = "") -> None:
    """Write a package whose build writes when it starts and ends in its log, after `build`: 10 s apart, for the next
    build to start meanwhile, even on a loaded machine.
    """
    write_spec(root, name, requires, files=f"/usr/share/xcraft-test/{name}")
    spec = root / f"base/{name}/{name}.spec"
    timed = f"%build\n{build}\necho start=$(date +%s.%N)\nsleep 10\necho end=$(date +%s.%N)\n%install\n"
    spec.write_text(spec.read_text().replace("%install\n", timed))


def _span(root: Path, name: str) -> tuple[float, float]:
    """Return when the build of `name` started and ended, as its log says, see _timed()."""
    log = root.joinpath(f".xcraft/logs/{name}.log").read_text()
    return float(re.findall(r"^start=(\S+)$", log, re.MULTILINE)[-1]), float(
        re.findall(r"^end=(\S+)$", log, re.MULTILINE)[-1]
    )


def should_show_the_log_of_the_build_ready_rather_than_of_the_last_one(root: Path) -> None:
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    # like a build of other inputs interrupted since, the ready build keeps its log
    (root / ".xcraft/logs/trivial.log").write_text("interrupted\n")
    code, output = xcraft("log", "trivial")
    assert code == 0, output
    assert "Executing(%build)" in output
    assert "interrupted" not in output
    # none for other inputs: the last build here
    edit(root, "changed")
    assert xcraft("log", "trivial") == (0, "interrupted\n")


def should_show_the_builds_of_a_package(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(root)  # the directory is shown relative to it
    assert xcraft("info", "trivial") == (1, "trivial has no current build here")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    code, output = xcraft("info", "trivial")
    assert code == 0, output
    about = dict(re.findall(r"^(\w[\w ]*?)  +(\S.*?) *$", output, re.MULTILINE))
    (build,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*")
    assert about["version"].startswith("1.0-1+b1.")
    assert (about["build"], about["key"], about["directory"]) == ("final", build.name, str(build.relative_to(root)))
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d, in \d+s", about["built"])
    assert about["signed by"] == f"{build.parents[2].name}, yours"
    assert about["source"].split()[0] == next(build.glob("SRPMS/*.rpm")).name
    assert about["binaries"].split()[0] == next(build.glob("RPMS/**/*.rpm")).name
    # the current one only, but with --all, once the inputs change
    edit(root, "changed")
    error = "trivial has no current build here: xcraft info trivial --all shows the previous ones"
    assert xcraft("info", "trivial") == (1, error)
    assert xcraft("build", "trivial")[0] == 0
    code, output = xcraft("info", "trivial", "--all")
    assert code == 0, output
    _, latest, previous = output.splitlines()
    assert latest.split()[-1] == "current"
    assert previous.startswith(about["version"])
    assert previous.split()[-1] == "yours"


@pytest.mark.usefixtures("real_containers")  # for when they run
def should_build_the_packages_independent_of_each_other_at_once(root: Path) -> None:
    _timed(root, "first", build="echo 'warning: from first'")
    _timed(root, "second", build="echo 'warning: from second'")
    _timed(root, "after-first", requires="first")
    result = runner.invoke(app, ["build", "--jobs", "3", "first", "second", "after-first"])
    assert result.exit_code == 0, result.output
    assert results(result.stdout)[-1] == "3 built"
    first, second, after = (_span(root, name) for name in ("first", "second", "after-first"))
    # at the same time
    assert first[0] < second[1]
    assert second[0] < first[1]
    assert after[0] > first[1]  # once what it is built against is built
    # their warnings after their names
    assert "first       | warning: from first" in result.stderr
    assert "second      | warning: from second" in result.stderr


def should_build_all_the_packages_when_none_is_given(root: Path) -> None:
    code, output = xcraft("build", "--dry-run")
    assert code == 0, output
    assert output.splitlines() == ["build    trivial", "build    with-deps", "2 to build"]


def should_show_the_lint_and_the_diagnostics_after_the_names_of_their_packages_in_ci(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "true")
    result = runner.invoke(app, ["build", "trivial"])
    assert result.exit_code == 0, result.output
    assert "trivial | linting the spec\n" in result.stderr
    assert "trivial | indexing the dependencies\n" in result.stderr  # of its build, rather than the local repository
    # with others, padded to the longest name, with-deps
    edit(root, "linted again")
    result = runner.invoke(app, ["build", "--jobs", "1", "trivial", "with-deps"])
    assert result.exit_code == 0, result.output
    assert re.search(r"^trivial   \| \S*trivial\.spec:\S* [WE]: ", result.stdout, re.MULTILINE), result.stdout
    assert "trivial   | warning: bogus date in %changelog" in result.stderr
    assert "building 2 packages, 1 at once\n" in result.stderr
    assert "with-deps | building (2/2)\n" in result.stderr
    assert "building trivial" not in result.stderr  # nor a header of its step


def should_not_cache_a_build_when_its_spec_changed_meanwhile(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = root / "base/trivial/trivial.spec"

    def changing[**P](run_build: Callable[P, None]) -> Callable[P, None]:
        def changed(*args: P.args, **kwargs: P.kwargs) -> None:
            run_build(*args, **kwargs)
            spec.write_text(f"{spec.read_text()}# changed\n")  # during the build, once staged

        return changed

    monkeypatch.setattr(scheduler, "run_build", changing(scheduler.run_build))
    code, output = xcraft("build", "trivial")
    assert code == 1
    assert "base/trivial changed during the build, so it must be built again" in output
    assert states() == {"trivial": "missing", "with-deps": "missing"}


def should_parse_the_specs_as_hashed_when_edited_meanwhile(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(text := f"# not parsed yet\n{spec.read_text()}")

    def editing[**P](run: Callable[P, None]) -> Callable[P, None]:
        def edited(*args: P.args, **kwargs: P.kwargs) -> None:
            if args[1] == "specs":  # after the hashes of the directories, the keys of the cache, and undone after
                spec.write_text(text.replace("Version: 1.0", "Version: 2.0"))
            run(*args, **kwargs)
            spec.write_text(text)

        return edited

    monkeypatch.setattr(container, "run", editing(run := container.run))
    assert Project.find().parsed["trivial"].version == "1.0"
    monkeypatch.setattr(container, "run", run)
    spec.write_text(text.replace("Version: 1.0", "Version: 2.0"))
    assert Project.find().parsed["trivial"].version == "2.0"


def should_not_cache_a_build_when_its_spec_changed_since_the_builds_started(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = root / "base/trivial/trivial.spec"
    resolved_root = scheduler.resolved_root

    def changed(project: Project, name: str) -> object:
        # after the check of the directories of the keys, before the build tree has its files
        spec.write_text(f"{spec.read_text()}# changed\n")
        return resolved_root(project, name)

    monkeypatch.setattr(scheduler, "resolved_root", changed)
    code, output = xcraft("build", "trivial")
    assert code == 1
    assert "base/trivial changed since the builds started, so it must be built again" in output
    assert not list(root.glob(".xcraft/cache/builds/*/*/trivial"))


"""The prefix of the entries of the lock the builds on the host record, not shared but on the first architecture."""
UP_TO_DATE = "locked versions are up to date\nhint: pin new contents of the same versions with xcraft lock --update"
LOCK_HEADER = "source locked latest binaries"
TO_UPDATE = ["1 to update", "hint: apply these updates with xcraft lock --update"]


def lock_lines(*args: str) -> tuple[int, list[str]]:
    """Return the exit code of xcraft lock, and the lines of its output, without the alignment of its table."""
    code, output = xcraft("lock", *args)
    return code, [" ".join(line.split()) for line in output.splitlines()]


def should_refuse_a_binary_package_made_by_two_packages(root: Path) -> None:
    write_spec(root, "twin")
    spec = root / "base/twin/twin.spec"
    spec.write_text(spec.read_text().replace("Name: twin", "Name: trivial"))
    code, output = xcraft("build", "--dry-run")
    assert code == 1
    # on the architecture parsed first, maybe not the host's
    assert re.search(r"several packages make the same binary packages for \S+: trivial \(trivial, twin\)", output)


@pytest.mark.usefixtures("real_containers")  # of the runtime of the host, each time
def should_build_without_network_privileges_or_broken_pipes(root: Path) -> None:
    # without network but its loopback interface, without privileges, and with the pipes closed by their reader killing
    # their writer, as outside of rpmbuild; with sudo, which the root has not either, to try
    write_spec(root, "sandboxed", requires="python3 sudo")
    spec = root / "base/sandboxed/sandboxed.spec"
    network = (
        "import socket\n"
        "server = socket.create_server(('127.0.0.1', 0))\n"
        "socket.create_connection(server.getsockname())\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=5)\n"
        "except OSError:\n"
        "    print('no network')\n"
        "else:\n"
        "    raise SystemExit('network')\n"
    )
    checks = (
        f"python3 - <<'EOF'\n{network}EOF\n"
        "if sudo true; then exit 1; fi\n"
        "seq 1000000 2>seq.err | head -1\ntest ! -s seq.err || { cat seq.err; exit 1; }\n"
    )
    spec.write_text(spec.read_text().replace("%install\n", f"%build\n{checks}%install\n"))
    code, output = xcraft("build", "sandboxed")
    assert code == 0, output
    log = (root / ".xcraft/logs/sandboxed.log").read_text()
    assert "no network" in log
    assert '"no new privileges" flag is set' in log


@pytest.mark.usefixtures("real_containers")  # of the runtime of the host, each time
def should_build_in_a_root_of_the_build_requirements_only(root: Path) -> None:
    # python3, which the image has for xcraft, only in the build roots requiring it
    write_spec(root, "needy")
    spec = root / "base/needy/needy.spec"
    # with the group of the builder named, as the archives the builds make have it, and namespaces of its own, like
    # the sandboxes of bwrap that opam makes
    build = '%build\npython3 -c pass\ntest "$(id -gn)" = builder\nunshare --user --map-root-user true\n'
    spec.write_text(spec.read_text().replace("%install\n", f"{build}%install\n"))
    code, output = xcraft("build", "needy")
    assert code == 1, output
    assert "python3: command not found" in (root / ".xcraft/logs/needy.log").read_text()
    spec.write_text(spec.read_text().replace("BuildArch: noarch\n", "BuildArch: noarch\nBuildRequires: python3\n"))
    code, output = xcraft("build", "needy")
    assert code == 0, output


def should_install_the_upstream_packages_not_pinned_from_the_shell(root: Path) -> None:
    # typed in the shell: toyarch, of the upstream repository of the toys, is in no build root, so not pinned
    typed = root / "typed"
    typed.write_text(
        "dnf -q -y --enablerepo='*' install toyarch && root -c 'rpm -q toyarch' > /build/installed\nexit\n"
    )
    stdin = os.dup(0)
    with typed.open() as commands:
        os.dup2(commands.fileno(), 0)
        try:
            code, output = xcraft("shell", "trivial", "--local")
        finally:
            os.dup2(stdin, 0)
            os.close(stdin)
    assert code == 0, output
    assert (root / ".xcraft/build/trivial/installed").read_text().startswith("toyarch-")


def should_parse_and_build_the_specs_without_the_macros_undefined(root: Path) -> None:
    config = root / "xcraft.toml"
    config.write_text(config.read_text().replace('xenserver = "9"\n', 'xenserver = "9"\n_unique_build_ids = false\n'))
    write_spec(root, "unique")
    spec = root / "base/unique/unique.spec"
    spec.write_text(spec.read_text().replace("Release: 1", "Release: 1%{!?_unique_build_ids:.undefined}"))
    code, output = xcraft("build", "unique")
    assert code == 0, output
    assert list(root.glob(f".xcraft/cache/builds/*/{ARCH}/unique/*/RPMS/noarch/unique-1.0-1.undefined*.noarch.rpm"))


def should_make_the_static_archives_as_ar_does_in_its_deterministic_mode(root: Path) -> None:
    # with the time and the owner of their objects, stripped by brp-strip-static-archive after their install, then
    # checked against their members archived again by ar D: a symbol table, a long name and a time of its own
    (root / "base/archive").mkdir()
    (root / "base/archive/archive.spec").write_text(
        "Name: archive\nVersion: 1.0\nRelease: 1%{?dist}\nSummary: test\nLicense: MIT\n%global debug_package %{nil}\n"
        "%description\ntest\n%install\necho hello > hello.txt\nld -r -b binary -o data.o hello.txt\n"
        "ld -r -b binary -o a-member-with-a-long-name.o hello.txt\ntouch -d 2001-01-01 data.o\n"
        "mkdir -p %{buildroot}%{_libdir}\n"
        "ar rcsU %{buildroot}%{_libdir}/libarchive.a data.o a-member-with-a-long-name.o\n"
        "%check\nmkdir members && cd members\nar x %{buildroot}%{_libdir}/libarchive.a\n"
        "ar rcsD ../expected.a $(ar t %{buildroot}%{_libdir}/libarchive.a)\nar tv %{buildroot}%{_libdir}/libarchive.a\n"
        "cmp ../expected.a %{buildroot}%{_libdir}/libarchive.a\n"
        "%files\n%{_libdir}/libarchive.a\n"
    )
    (root / "lint/archive.rpmlintrc").write_text('addFilter("static-library-without-debuginfo")\n')
    code, output = xcraft("build", "archive")
    assert code == 0, output + (root / ".xcraft/logs/archive.log").read_text()


def should_build_again_after_dynamic_buildrequires_on_ours(root: Path) -> None:
    spec = root / "base/with-deps/with-deps.spec"
    # in a file the spec includes in the middle of %prep, with a macro of its BuildRequires, which rpmspec -P parses
    # without the header of the section
    write_spec(root, "macros", files="/usr/lib/rpm/macros.d/macros.dynamic")
    macros = root / "base/macros/macros.spec"
    macros.write_text(macros.read_text().replace("touch ", "echo '%%dynamic 1' > "))
    (root / "base/with-deps/dynamic.inc").write_text("%generate_buildrequires\necho trivial\n\n")
    spec.write_text(spec.read_text().replace("trivial\n", "macros\nSource0: dynamic.inc\n", 1).replace(
        "mkdir %{name}-%{version}\n", "mkdir %{name}-%{version}\n%if 0%{?dynamic}\n%include %{SOURCE0}\n%endif\n"
    ))  # fmt: skip
    write_spec(root, "user", "with-deps")
    # and trivial, once planned, comes to need leaf too
    write_spec(root, "leaf")
    trivial = root / "base/trivial/trivial.spec"
    trivial.write_text(trivial.read_text().replace("%prep", "%generate_buildrequires\necho leaf\n\n%prep"))
    # not known to need trivial: built alone, then again after it, and what needs it skipped meanwhile; as many times
    # as the builds find more
    code, output = xcraft("build", "user")
    assert code == 0, output
    assert "↻ with-deps: " in output
    assert "↻ trivial: " in output
    assert "- user skipped: required builds did not complete: with-deps" in output
    assert [line.split(" built")[0] for line in results(output) if line[0] == "✓"] == [
        "✓ macros",
        "✓ leaf",
        "✓ trivial",
        "✓ with-deps",
        "✓ user",
    ]
    assert load_builds(Project.find()).buildrequires.of(ARCH) == {"trivial": ["leaf"], "with-deps": ["trivial"]}


def should_record_the_files_our_builds_provide(root: Path) -> None:
    # xcraft does not know which files our packages provide before they are built
    write_spec(root, "tool", files="/usr/bin/xcraft-test-tool")
    write_spec(root, "tool-user", "/usr/bin/xcraft-test-tool")
    code, output = xcraft("build", "tool-user")
    assert code == 1
    assert "its build root cannot be resolved: nothing provides /usr/bin/xcraft-test-tool" in output
    # then the build of tool records it, even when tool-user failed meanwhile, in parallel: built again after it
    code, output = xcraft("build", "tool", "tool-user", "--jobs", "2")
    assert code == 0, output
    assert "↻ tool-user: its inputs changed since it failed" in output
    assert [line.split(" in ")[0] for line in results(output) if line[0] == "✓"] == [
        "✓ tool built",
        "✓ tool-user built",
    ]
    assert load_builds(Project.find()).provides.of(ARCH) == {"tool": ["/usr/bin/xcraft-test-tool"]}


def should_refuse_build_roots_with_upstream_packages_named_like_ours(root: Path) -> None:
    # upstream's bc, instead of ours, never built since nothing is known to need it
    write_spec(root, "bc")
    write_spec(root, "bc-user", "/usr/bin/bc")
    code, output = xcraft("build", "bc-user")
    assert code == 1
    assert "its build root has the upstream bc (ours from bc)" in output


def should_put_ours_in_build_roots_instead_of_upstream_ones(root: Path) -> None:
    # kernel-headers comes with gcc, through glibc-devel: ours rather than upstream's, built first
    write_spec(root, "kernel-headers", files="/usr/include/xcraft-test.h")
    spec = root / "base/kernel-headers/kernel-headers.spec"
    spec.write_text(spec.read_text().replace("Version: 1.0", "Version: 99"))
    write_spec(root, "compiled", "gcc")
    code, output = xcraft("build", "compiled")
    assert code == 0, output
    assert [line.split(" built")[0] for line in results(output)[:2]] == ["✓ kernel-headers", "✓ compiled"]
    project = Project.find()
    assert "kernel-headers" in project.deps["compiled"]
    # the upstream one in the lock, like for the image, which the build does not get
    roots = load_lock(project).roots
    assert "kernel-headers" in roots.of(ARCH)["compiled"]
    assert re.search(
        r"^ kernel-headers .* xcraft-[0-9a-f]{8}-compiled\s", project.log("compiled").read_text(), re.MULTILINE
    )
    # and ccache, for a compiler
    assert "ccache" in roots.shared["compiled"]


def write_toypc(root: Path) -> None:
    """Write the spec of our toypc, with a pkg-config file, for which rpm generates pkgconfig(toypc)."""
    write_spec(root, "toypc", "pkgconf-pkg-config", files="/usr/share/pkgconfig/toypc.pc")
    spec = root / "base/toypc/toypc.spec"
    pc = "%{buildroot}/usr/share/pkgconfig/toypc.pc"
    spec.write_text(
        spec.read_text().replace(
            f"touch {pc}", f"printf 'Name: toypc\\nDescription: test\\nVersion: %{{version}}\\n' > {pc}"
        )
    )


def should_put_ours_in_build_roots_for_the_capabilities_rpm_generates(root: Path) -> None:
    # toypc-user requires pkgconfig(toypc), which rpm generates for our toypc, from its pkg-config file: unknown to the
    # metadata of ours, from the specs, the build root of toypc-consumer has the upstream toypc, until the build of ours
    # records it, as an upstream package requires it
    write_toypc(root)
    write_spec(root, "toypc-consumer", "toypc-user")
    code, output = xcraft("build", "toypc", "toypc-consumer")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output) if line[0] == "✓"] == [
        "✓ toypc built",
        "✓ toypc-consumer built",
    ]
    project = Project.find()
    assert load_builds(project).provides.of(ARCH)["toypc"] == ["pkgconfig(toypc) = %{version}"]
    log = project.log("toypc-consumer").read_text()
    assert re.search(r"^ toypc .* xcraft-[0-9a-f]{8}-toypc-consumer\s", log, re.MULTILINE), log


def should_record_no_capabilities_for_the_upstream_packages_ours_replace(root: Path) -> None:
    # the upstream toypc-user, the only package requiring pkgconfig(toypc), is replaced by ours, which does not: like
    # iptables-legacy, of EPEL on some architectures only, its requirements would make the records differ by them
    write_toypc(root)
    write_spec(root, "toypc-user")
    code, output = xcraft("build", "toypc")
    assert code == 0, output
    assert "toypc" not in load_builds(Project.find()).provides.of(ARCH)


def should_say_what_ours_does_not_provide_that_upstream_packages_require(root: Path) -> None:
    # toypc-user requires pkgconfig(toypc), which ours does not provide: a BuildRequires on toypc would not help
    write_spec(root, "toypc")
    write_spec(root, "toypc-consumer", "toypc-user")
    code, output = xcraft("build", "toypc", "toypc-consumer")
    assert code == 1, output
    assert (
        "its build root has the upstream toypc, as ours, from toypc, does not meet what toypc-user requires "
        "pkgconfig(toypc): make ours provide it"
    ) in " ".join(output.split())


def should_replace_image_packages_by_ours_in_build_roots(root: Path) -> None:
    # openblas-srpm-macros is in the image, and harmless to replace, by one requiring a pinned package it does not have
    write_spec(root, "openblas-srpm-macros", files="/usr/share/xcraft-test/openblas-srpm-macros")
    spec = root / "base/openblas-srpm-macros/openblas-srpm-macros.spec"
    spec.write_text(spec.read_text().replace("Summary: test", "Requires: toyrun\nSummary: test"))
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert [line.split(" built")[0] for line in results(output)[:2]] == ["✓ openblas-srpm-macros", "✓ trivial"]
    log = root.joinpath(".xcraft/logs/trivial.log").read_text()
    assert re.search(r"^Downgrading:\n openblas-srpm-macros .* xcraft-[0-9a-f]{8}-trivial\s", log, re.MULTILINE)
    assert re.search(r"^ toyrun .* xcraft-pinned ", log, re.MULTILINE), log


def should_share_the_dnf_lock_between_containers(root: Path) -> None:
    logs = [root / f"lock-{i}.log" for i in range(2)]
    container.built_image(Project.find())  # before the threads, which would both build it

    def hold(log: Path) -> None:
        script = f"{container.DNF_LOCK} sh -c 'date +%s.%N; sleep 1; date +%s.%N'"
        container.run_container(Project.find(), script, container=f"xcraft-test-{log.stem}", volumes=[], log=log)

    threads = [threading.Thread(target=hold, args=(log,)) for log in logs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    (a_start, a_end), (b_start, b_end) = (sorted(map(float, log.read_text().split())) for log in logs)
    assert a_end <= b_start or b_end <= a_start


def should_skip_dependents_when_a_build_fails(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello"', 'echo "build failure"; exit 3'))
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, output = xcraft("build", "with-deps")
    assert code == 1
    assert "✗ trivial: failed, see " in output
    # among the messages: the whole log, folded, in CI, then the failed rpmbuild step
    log = output[output.index("::group::full trivial build log\n") : output.index("::endgroup::\n")]
    assert "Executing(%prep)" in log
    # then its end, after the name of the package, padded to the longest of the builds, with-deps
    end = output[output.index("::endgroup::\n") :]
    assert "trivial   | + echo 'build failure'" in end
    assert "trivial   | full log: xcraft log trivial" in end
    assert "- with-deps skipped: required builds did not complete: trivial" in output
    assert results(output)[-1] == "1 failed, 1 skipped"
    code, output = xcraft("log", "trivial", "--step", "build", "--grep", "failure")
    assert code == 0
    assert "build failure" in output


def should_report_missing_archives_and_broken_specs(root: Path) -> None:
    write_manifest(root / "base/trivial/sources", {"trivial-1.0.tar.gz": "0" * 64})
    (root / "base/broken").mkdir()
    (root / "base/broken/broken.spec").write_text("Name: broken\n%if\n")
    code, output = xcraft("build", "trivial", "broken")
    assert code == 1
    assert "trivial-1.0.tar.gz is not in the source cache, the remote storage, nor at a URL of the spec" in output
    assert "✗ broken: " in output
    assert re.search(r"^broken +error *$", xcraft("status")[1], re.MULTILINE)


@pytest.mark.usefixtures("me")
def should_not_build_packages_whose_specs_exclude_the_architecture(root: Path) -> None:
    # like rpmbuild, for the architecture of the target, x86_64 for x86_64_v2
    other, here = ("aarch64", "x86_64") if ARCH == "x86_64_v2" else ("x86_64", "aarch64")
    for name, tag in (("elsewhere", f"ExclusiveArch: {other}"), ("excluded", f"ExcludeArch: {here}")):
        write_spec(root, name)
        spec = root / f"base/{name}/{name}.spec"
        spec.write_text(spec.read_text().replace("BuildArch: noarch\n", f"{tag}\n") + "%changelog\n")
    # those needing it on its architectures only, and on this one too
    write_spec(root, "careful")
    spec = root / "base/careful/careful.spec"
    spec.write_text(
        spec.read_text().replace("%description", f"%ifarch {other}\nBuildRequires: elsewhere\n%endif\n%description")
    )
    write_spec(root, "user", "elsewhere")
    code, output = xcraft("build")
    assert code == 1, output
    assert sorted(line.split(" built")[0] for line in results(output)[:-1]) == [
        "✓ careful",
        "✓ trivial",
        "✓ with-deps",
        "✗ user: its build root cannot be resolved: nothing provides elsewhere: elsewhere does, whose spec excludes "
        + ARCH,
    ]
    code, output = xcraft("build", "elsewhere", "excluded")
    assert code == 2, output
    # in a box, wrapped at another place on each architecture, by the length of its name
    assert f"the RPM specs exclude {ARCH} for these packages: elsewhere, excluded" in " ".join(
        output.replace("│", " ").split()
    )
    # but they are cleaned, like by the clean of another architecture on its builder
    code, output = xcraft("clean", "elsewhere", "--dry-run", "--local")
    assert code == 0, output
    # numbered all the same, with its release, from the specs of the architectures it is built for
    builds = (root / "xcraft.builds").read_text()
    assert "elsewhere.build = 1\n" in builds
    assert 'elsewhere.evr = "1.0-1"\n' in builds
    assert "excluded.build = 1\n" in builds
    # and bumped on any of them
    code, output = xcraft("bump", "elsewhere")
    assert code == 0, output
    assert output == "elsewhere: 1.0-1 -> 1.0-2\n"


@pytest.mark.usefixtures("me")
def should_bump_the_release_with_a_changelog_entry(root: Path) -> None:
    code, output = xcraft("bump", "trivial", "-m", "Rebuild")
    assert code == 0, output
    assert output == "trivial: 1.0-1 -> 1.0-2\n"
    spec = (root / "base/trivial/trivial.spec").read_text()
    assert "Release: 2%{?dist}\n" in spec
    assert "%changelog\n* " in spec
    assert " Me <me@example.com> - 1.0-2\n- Rebuild\n\n* Mon Jul 10 2026 Test User" in spec
    # without a message, an empty item to fill in, which rpm accepts
    code, output = xcraft("bump", "trivial")
    assert code == 0, output
    assert " Me <me@example.com> - 1.0-3\n-\n\n" in (root / "base/trivial/trivial.spec").read_text()
    assert xcraft("build", "trivial")[0] == 0
    # once per branch: a second bump warns, still bumping
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    code, output = xcraft("bump", "trivial")
    assert (code, output) == (0, "trivial: 1.0-3 -> 1.0-4\n")
    code, output = xcraft("bump", "trivial")
    assert code == 0, output
    assert "warning: trivial was already bumped in this branch, to 1.0-4\n" in output
    assert "hint: a branch bumps each package once: for the next changes, add a line to the changelog entry" in output
    assert "trivial: 1.0-4 -> 1.0-5\n" in output
    # a changelog changed with the release of the main branch, like a bump it made too, after a rebase: warned
    git(root, "checkout", "-qf", "master")
    git(root, "checkout", "-qb", "rebased")
    spec_path = root / "base/trivial/trivial.spec"
    spec_path.write_text(spec_path.read_text().replace(" - 1.0-3\n-\n", " - 1.0-3\n- Fix\n"))
    code, output, errors = streams("build", "--ids")
    assert code == 0, errors
    assert (
        "warning: trivial: its changelog changed since master, but not its release, 1.0-3, so its builds would have "
        "the release of those of master" in " ".join(errors.split())
    )
    assert "hint: bump it, once in the branch: xcraft bump trivial" in " ".join(errors.split())
    # a spec that cannot be parsed, like after a merge of two patches of the same number: its error, not a bump to do
    spec_path.write_text(spec_path.read_text().replace("%description\n", "Patch1: a\nPatch1: b\n%description\n", 1))
    recorded = (root / "xcraft.builds").read_text()
    code, output = xcraft("build", "--ids")
    assert code == 1, output
    assert output == "the specs cannot be parsed: trivial: patch 1 defined multiple times"
    assert (root / "xcraft.builds").read_text() == recorded
    # the builds, which go on for the other packages, warn of it
    code, output, errors = streams("build", "trivial")
    assert code == 1, output
    warning = "trivial: its spec cannot be parsed, so its release is unknown: patch 1 defined multiple times\n"
    assert f"warning: {warning}" in errors
    assert "bump it" not in errors
    # not a change of the spec alone
    git(root, "checkout", "-qf", "master")
    edit(root, "changed")
    code, output, errors = streams("build", "--ids")
    assert code == 0, errors
    assert "warning" not in errors


@pytest.mark.usefixtures("me")
def should_bump_the_version_of_packages_sharing_an_archive(root: Path) -> None:
    archives = root / "archives"
    archives.mkdir()
    (archives / "trivial-2.0.tar.gz").write_bytes(b"new")
    spec = root / "base/trivial/trivial.spec"
    source = f"Source0: file://{archives}/trivial-%{{version}}.tar.gz\n"
    spec.write_text(spec.read_text().replace("License: MIT\n", f"License: MIT\n{source}"))
    (root / "base/trivial/sources").write_text(f"{'0' * 64}  trivial-1.0.tar.gz\n")
    # another package of the same archive, through a link
    twin = root / "base/twin"
    twin.mkdir()
    (twin / "twin.spec").write_text(spec.read_text().replace("Name: trivial", "Name: twin"))
    (twin / "sources").symlink_to("../trivial/sources")
    (root / "xcraft.toml").write_text(f'same_version = [["trivial", "twin"]]\n{TOML}')
    code, output = xcraft("bump", "twin", "--version", "2.0")
    assert code == 0, output
    assert "trivial: 1.0-1 -> 2.0-1\ntwin: 1.0-1 -> 2.0-1\n" in output
    assert "Version: 2.0\nRelease: 1%{?dist}\n" in spec.read_text()
    assert " Me <me@example.com> - 2.0-1\n- Update to 2.0\n" in (twin / "twin.spec").read_text()
    digest = hashlib.sha256(b"new").hexdigest()
    assert (root / "base/trivial/sources").read_text() == f"{digest}  trivial-2.0.tar.gz\n"
    assert (twin / "sources").is_symlink()
    assert (root / ".xcraft/cache/sources" / digest / "trivial-2.0.tar.gz").read_bytes() == b"new"


@pytest.mark.usefixtures("me")
@pytest.mark.parametrize("version", ["1.9", "1.10", "1.010", "1.10~rc1"])
def should_refuse_a_bump_to_a_version_not_greater(root: Path, version: str) -> None:
    twin = root / "base/twin"
    twin.mkdir()
    spec = root / "base/trivial/trivial.spec"
    (twin / "twin.spec").write_text(
        spec.read_text()
        .replace("Name: trivial", "Name: twin")
        .replace("Version: 1.0", "%global upver 1.10\nVersion: %{upver}")
    )
    (root / "xcraft.toml").write_text(f'same_version = [["trivial", "twin"]]\n{TOML}')
    paths = [spec, twin / "twin.spec", root / "base/trivial/sources", root / "xcraft.lock"]
    before = {path: path.read_bytes() for path in paths}
    code, output = xcraft("bump", "trivial", "--version", version)
    assert code == 1
    assert f"twin: --version {version} must be greater than current version 1.10" in output
    assert {path: path.read_bytes() for path in paths} == before


def should_refuse_bumps_and_patchsets_of_no_known_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    copy_project(tmp_path / "project")
    monkeypatch.setenv("XCRAFT_PROJECT", str(tmp_path / "project"))
    for args, error in [(["bump"], "Missing argument 'packages'"),
                        (["patchset", str(tmp_path), "--package", "nope"], "unknown package: nope")]:  # fmt: skip
        code, output = xcraft(*args)
        assert code == 2
        assert error in output


def should_stop_a_build_when_its_log_grows_too_large(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container, "MAX_LOG_SIZE", 2**20)
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text().replace('echo "hello" > hello.txt', "yes looping | tr -d '\\n'")
    )  # in a single line
    code, output = xcraft("build", "trivial")
    assert code == 1
    assert "✗ trivial: its log got larger than 1 MiB, so it was stopped" in output
    name = f"xcraft-{Project.find().id}-trivial"
    assert subprocess.run(["podman", "container", "exists", name], check=False).returncode != 0


def should_stop_its_containers_when_terminated(root: Path) -> None:
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello" > hello.txt', "sleep 600"))
    name = f"xcraft-{Project.find().id}-trivial"

    def exists() -> bool:
        return subprocess.run(["podman", "container", "exists", name], check=False).returncode == 0

    with subprocess.Popen([sys.executable, "-m", "xcraft", "build", "trivial"], cwd=root) as build:
        try:
            while not exists():
                assert build.poll() is None
                time.sleep(0.1)
            build.terminate()  # like kill, or a systemd unit stopping
            assert build.wait(60) == 130
            assert not exists()
        finally:
            build.kill()
            subprocess.run(["podman", "rm", "--force", "--time", "0", "--ignore", name], check=True)


def should_lock_upstream_sources_when_builds_need_them(root: Path) -> None:
    assert xcraft("build", "trivial")[0] == 0
    lock = load_lock(Project.find())
    assert "rpm" in lock.sources  # of the image
    builds = load_builds(Project.find())
    assert (builds.requires, builds.provides, builds.buildrequires) == (Recorded(), Recorded(), Recorded())

    # a BuildRequires of a source package not locked yet
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: lzo-devel"))
    code, output = xcraft("build", "trivial", "--locked")
    assert code == 1
    assert re.search(r"upstream packages aren't locked, but --locked forbids locking them: .*\blzo\b", output), output
    assert "lzo" not in load_lock(Project.find()).sources
    assert xcraft("build", "trivial")[0] == 0
    assert "lzo" in load_lock(Project.find()).sources
    assert xcraft("build", "trivial", "--locked") == (0, "1 cached\n")
    assert xcraft("lock", "--update", "lzo-devel")[1] == "0 updated\n"


def should_refuse_to_pin_upstream_packages_of_several_architectures(root: Path) -> None:
    # toymulti, for x86_64 and i686 in the repositories of x86_64: one architecture would be pinned by chance
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: toymulti"))
    code, output = xcraft("build", "trivial", "--dry-run")
    assert code == 1
    assert "upstream packages of several architectures, which the lock cannot pin: toymulti" in output, output


def should_pin_the_upstream_packages_chosen_among_those_of_a_name(root: Path) -> None:
    # toylib, of toylib-2 too, locked, in a later version than the one required
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: toylib = 1-1"))
    lock = load_lock(Project.find())
    lock.sources |= {"toylib-1": "1-1", "toylib-2": "2-1"}
    save_lock(Project.find(), lock)
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    pins = load_lock(Project.find()).binaries
    assert {arch: (p["toylib"].evr, p["toylib"].source) for arch, p in pins.items()} == dict.fromkeys(
        pins, ("1-1", "toylib-1")
    )
    # one by name
    spec = root / "base/with-deps/with-deps.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: toylib = 2-1"))
    code, output = xcraft("build", "with-deps")
    assert code == 1
    expected = "resolved in several versions, of which the lock can pin one only: toylib 1-1.noarch and 2-1.noarch"
    assert expected in " ".join(output.split())


def publish_again(repos: Path, toylib: str) -> None:
    """Publish toylib 2-1 again in `repos`, from the spec `toylib`."""
    (repos / "toylib.spec").write_text(toylib)
    container.run(
        Project.find().on_host(),
        "republish",
        # the same each time, for what is resolved from it to be shared
        "SOURCE_DATE_EPOCH=0 rpmbuild -bb --define '_buildhost xcraft' --define 'use_source_date_epoch_as_buildtime 1'"
        " --define '_topdir /tmp/b' --define 'toyver 2' /repos/toylib.spec && for d in /repos/*64*; do"
        " cp /tmp/b/RPMS/noarch/*.rpm $d && createrepo_c -q $d; done",
        volumes=[f"{repos}:/repos"],
        show="publishing toylib again",
    )


def should_resolve_with_the_pinned_packages_when_published_again(root: Path, tmp_path: Path) -> None:
    repos, spec = tmp_path / "repos", root / "base/trivial/trivial.spec"
    shutil.copytree(TOYS, repos)
    toml = TOML.replace(f"file://{TOYS}/", f"file://{repos}/") + '\n[publish]\nextra = ["toylib"]\n'
    (root / "xcraft.toml").write_text(toml)
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: toylib"))
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    before = load_lock(Project.find())
    assert "toylib" in before.roots.of(ARCH)["trivial"]
    # toylib 2-1 again, which needs toyrun now
    toylib = (
        (UPSTREAM / "toylib.spec").read_text().replace("%package -n toylib", "%package -n toylib\nRequires: toyrun")
    )
    publish_again(repos, toylib)
    # another repository has the pinned one
    old = f'[repos.old]\nbaseurl = "file://{TOYS}/{{arch}}/"\ngpgcheck = false\n\n[iso]'
    (root / "xcraft.toml").write_text(toml.replace("[iso]", old))
    shutil.rmtree(root / ".xcraft/cache/resolved")
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    lock = load_lock(Project.find())
    assert (lock.binaries, lock.roots) == (before.binaries, before.roots)
    # none has it: to be pinned again
    (root / "xcraft.toml").write_text(toml)
    spec.write_text(spec.read_text().replace('"hello"', '"hello again"'))
    shutil.rmtree(root / ".xcraft/cache/resolved")
    code, output = xcraft("build", "trivial")
    assert code == 1
    assert (
        "the repositories have other contents of the pinned toylib-2: xcraft lock --update toylib-2 pins them again"
        in " ".join(output.split())
    ), output
    assert load_lock(Project.find()) == before  # still, rather than with what the other one needs
    # until a repository has it again
    repos.rename(tmp_path / "again")
    shutil.copytree(TOYS, repos)
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert load_lock(Project.find()).roots == before.roots
    shutil.rmtree(repos)
    (tmp_path / "again").rename(repos)
    assert xcraft("lock", "--update", "toylib-2")[0] == 0
    lock = load_lock(Project.find())
    assert lock.binaries[ARCH]["toylib"].sha256 != before.binaries[ARCH]["toylib"].sha256
    code, output = xcraft("build", "trivial")
    assert code == 0, output


def should_keep_the_build_roots_when_packages_of_the_root_are_published_again(root: Path, tmp_path: Path) -> None:
    repos, spec = tmp_path / "repos", root / "base/trivial/trivial.spec"
    shutil.copytree(TOYS, repos)
    (root / "xcraft.toml").write_text(
        TOML.replace(f"file://{TOYS}/", f"file://{repos}/").replace('"bash", "bzip2"', '"toylib", "bash", "bzip2"')
    )
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: bc"))
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    before = load_lock(Project.find())
    assert "toylib" in before.root[ARCH]
    # toylib 2-1 again, which needs toyrun in the build root of trivial now
    toylib = (UPSTREAM / "toylib.spec").read_text()
    conditional = "%package -n toylib\nRequires: (toyrun if bc)"
    publish_again(repos, toylib.replace("%package -n toylib", conditional))
    shutil.rmtree(root / ".xcraft/cache/resolved")
    code, output = xcraft("build", "trivial")
    assert code == 1, output
    expected = (
        "the repositories have other contents of the pinned toylib-2: xcraft lock --update toylib-2 pins them again"
    )
    assert expected in " ".join(output.split())
    assert load_lock(Project.find()) == before
    # but not another change of a build root
    with_deps = root / "base/with-deps/with-deps.spec"
    with_deps.write_text(
        with_deps.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: toyarch")
    )
    assert xcraft("build", "--ids")[0] == 0
    lock = load_lock(Project.find())
    assert lock.roots.of(ARCH)["with-deps"] == ["toyarch"]
    assert lock.roots.of(ARCH)["trivial"] == before.roots.of(ARCH)["trivial"]


def should_lock_versions_that_all_the_architectures_have(root: Path) -> None:
    # toyarch 2 is only for x86_64: toyarch is locked in the version all the architectures have
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: toyarch"))
    # toyrun, published, locked in an older version, has a newer one all the architectures have
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["toyrun"]\n')
    lock = load_lock(Project.find())
    lock.sources["toyrun"] = "1-1"
    save_lock(Project.find(), lock)
    assert xcraft("build", "trivial")[0] == 0
    assert load_lock(Project.find()).sources["toyarch"] == "1-1"
    assert xcraft("lock", "--outdated", "toyarch") == (0, f"{UP_TO_DATE}\n")
    # the hint apart from the results, for a pipe or file to get the results only
    assert streams("lock", "--outdated", "toyarch") == (
        0,
        "locked versions are up to date\n",
        "hint: pin new contents of the same versions with xcraft lock --update\n",
    )
    # by binary name, of the locked versions only
    assert xcraft("lock", "--outdated", "toyarch-new")[1].endswith("these packages aren't locked: toyarch-new")
    table = [LOCK_HEADER, "toyrun 1-1 2-1 toyrun"]
    assert lock_lines("--outdated", "toyarch", "toyrun") == (1, [*table, *TO_UPDATE])
    assert load_lock(Project.find()).sources["toyrun"] == "1-1"
    assert lock_lines("--outdated", "--update", "toyrun")[0] == 2
    assert load_lock(Project.find()).sources["toyrun"] == "1-1"
    assert lock_lines("--update", "toyarch", "toyrun") == (0, [*table, "1 updated"])
    assert load_lock(Project.find()).sources["toyrun"] == "2-1"
    # with all the binary packages locked of it
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["toyrun-bin"]\n')
    assert xcraft("build", "--ids")[0] == 0
    lock = load_lock(Project.find())
    lock.sources["toyrun"] = "1-1"
    save_lock(Project.find(), lock)
    assert lock_lines("--outdated", "toyrun") == (1, [LOCK_HEADER, "toyrun 1-1 2-1 toyrun, toyrun-bin", *TO_UPDATE])


def should_take_the_source_packages_the_image_locks_meanwhile(root: Path) -> None:
    # python-six, of the image, has no binary package of its name, but python3-six
    (root / "xcraft.lock").unlink()
    code, output = xcraft("lock", "--update", "python-six")
    assert (code, output.splitlines()[-1]) == (0, "0 updated"), output


def should_lock_only_versions_whose_source_packages_are_published(root: Path) -> None:
    # the source packages of the toys, of toyrun 1 only, while the repositories have toyrun 2 too
    toys = f'baseurl = "file://{TOYS}/{{arch}}/"\n'
    toml = f'{TOML.replace(toys, f'{toys}source_baseurl = "file://{TOYS}/Source/"\n')}\n[publish]\nextra = ["toyrun"]\n'
    (root / "xcraft.toml").write_text(toml)
    assert xcraft("build", "--ids")[0] == 0
    assert load_lock(Project.find()).sources["toyrun"] == "1-1"
    # not updated to a version whose source package is not published
    expected = "toyrun 2-1: upstream has not published the source RPM, kept at 1-1\n"
    assert xcraft("lock", "--outdated", "toyrun") == (0, f"{expected}{UP_TO_DATE}\n")
    code, output = xcraft("lock", "--update", "toyrun")
    assert (code, output.splitlines()[0], output.splitlines()[-1]) == (0, expected.strip(), "0 updated")
    assert load_lock(Project.find()).sources["toyrun"] == "1-1"
    # nor kept in a version locked whose source package is not published, but the latest one with one
    lock = load_lock(Project.find())
    lock.sources["toyrun"] = "2-1"
    save_lock(Project.find(), lock)
    code, lines = lock_lines("--update", "toyrun")
    held = expected.strip().removesuffix(", kept at 1-1")
    assert (code, lines[:3]) == (0, [held, LOCK_HEADER, "toyrun 2-1 1-1 toyrun"])
    assert load_lock(Project.find()).sources["toyrun"] == "1-1"


def should_pin_what_is_published_on_all_the_architectures(root: Path) -> None:
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["bc"]\n')
    assert xcraft("build", "--ids")[0] == 0
    lock = load_lock(Project.find())
    # what is published, pinned when preparing, for all the architectures
    assert lock.runtime.keys() == {"x86_64_v2", "aarch64"}
    assert {"bc", "glibc"} <= set(lock.runtime[ARCH]) <= lock.binaries[ARCH].keys()
    # what the lock has, until it can be resolved, which publishing needs
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["no-such-package"]\n')
    assert xcraft("build", "--ids")[0] == 0
    assert load_lock(Project.find()).runtime == lock.runtime
    with pytest.raises(ResolutionError, match=f"cannot install, on {ARCH}: no-such-package"):
        resolution.published(Project.find())
    # the sources of what is published no more leave the lock, the others keep their versions
    (root / "xcraft.toml").write_text(TOML)
    assert xcraft("build", "--ids")[0] == 0
    sources = load_lock(Project.find()).sources
    assert "bc" in lock.sources
    assert "bc" not in sources
    assert sources == {s: v for s, v in lock.sources.items() if s in sources}


@pytest.mark.skipif(ARCH != "x86_64_v2", reason="the tools of the ISO are for x86_64")
def should_pin_and_install_the_tools_making_the_iso(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # with bc, which nothing else needs, in the repository of the ISO: published, for the snapshot to have it
    iso = 'installer = ["bash"]\npackages = ["bc"]\n'
    (root / "xcraft.toml").write_text(f"{TOML}{iso}")
    assert xcraft("build", "--ids")[0] == 0
    project = Project.find()
    lock = load_lock(project)
    # pinned when preparing, with what the installer needs
    assert set(iso_tools(project.arch)) <= set(lock.iso[project.arch]) <= lock.binaries[project.arch].keys()
    assert {"bash", "glibc", "bc"} <= set(lock.runtime[project.arch]) <= lock.binaries[project.arch].keys()
    assert "bc" in lock.runtime["aarch64"]  # with its ISO too
    assert {"dosfstools", "libisoburn", "memtest86+", "mtools", "syslinux"} <= lock.sources.keys()  # by source
    # and those of aarch64, without the BIOS's
    assert lock.iso.keys() == {project.arch, "aarch64"}
    assert set(ISO_TOOLS) <= set(lock.iso["aarch64"]) <= lock.binaries["aarch64"].keys()
    assert not {"memtest86+", "syslinux-nonlinux"} & set(lock.iso["aarch64"])
    # the tools, which cannot be installed, kept as the lock has them, but not what is published
    with monkeypatch.context() as patch:
        patch.setattr(resolution, "ISO_TOOLS", [*ISO_TOOLS, "no-such-package"])
        (root / "xcraft.toml").write_text(f'{TOML}{iso}\n[publish]\nextra = ["toyrun"]\n')
        assert xcraft("build", "--ids")[0] == 0
    updated = load_lock(project)
    assert "toyrun" in updated.runtime[ARCH]
    assert updated.iso == lock.iso
    lock = updated
    # installed from the pinned packages
    with project.tmp_dir("tools") as work:
        record = f"{container.DNF_LOCK} python3 /xcraft/record.py /work/tools.json"
        container.run(
            project, "tools", f"{install_tools(project.arch)} && {record}", volumes=[f"{work}:/work"], install=True
        )
        _check_installed_tools(project, work / "tools.json")
        del lock.iso[project.arch][0]
        save_lock(project, lock)
        with pytest.raises(RuntimeError, match="the tools making the ISO are not those pinned in the lock: "):
            _check_installed_tools(project, work / "tools.json")


@pytest.mark.parametrize(("kind", "package"), [("sign", "rpm-sign"), ("lint", "rpmlint")])
def should_pin_the_side_images_apart_from_the_build_image(root: Path, kind: str, package: str) -> None:
    project = Project.find()
    lock = load_lock(project)
    # pinned when preparing, on every architecture, without the image's
    assert getattr(lock, kind).keys() == lock.image.keys()
    for arch, names in getattr(lock, kind).items():
        assert {package} <= set(names) <= lock.binaries[arch].keys()
        assert not set(names) & set(lock.image[arch])
    # rpm-sign of the locked rpm
    assert lock.binaries[ARCH]["rpm-sign"].evr == lock.binaries[ARCH]["rpm"].evr
    # installed from the pinned packages
    image = container.side_image(project, kind)
    installed = container.image_packages(project, image)
    assert all(installed[n].evr == lock.binaries[ARCH][n].evr for n in getattr(lock, kind)[ARCH])


def should_install_the_packages_a_side_image_is_pinned_again_with(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # toyrun, of two versions, the only package of the signing image
    monkeypatch.setitem(container.SIDE_IMAGES, "sign", ["toyrun"])

    def installed() -> str:
        image = container.side_image(project := Project.find(), "sign")
        return container.image_packages(project, image)["toyrun"].evr

    lock = load_lock(Project.find())
    lock.sources["toyrun"] = "1-1"
    save_lock(Project.find(), lock)
    assert xcraft("build", "--ids")[0] == 0
    assert installed() == "1-1"
    assert xcraft("lock", "--update", "toyrun")[0] == 0
    assert installed() == "2-1"


def should_publish_image_packages_that_our_packages_require(root: Path) -> None:
    # a script of trivial run by sh, of bash, in the image: published, as the snapshot does not have the image
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text()
        .replace('echo "hello" > hello.txt', 'printf "#!/bin/sh\\necho hello\\n" > hello.sh')
        .replace("cp %{name}-%{version}/hello.txt %{buildroot}/usr/share/%{name}/",
                 "install -m 755 %{name}-%{version}/hello.sh %{buildroot}/usr/share/%{name}/")
        .replace("/usr/share/%{name}/hello.txt", "/usr/share/%{name}/hello.sh")
    )  # fmt: skip
    assert xcraft("build", "--ids")[0] == 0
    assert "bash" not in load_lock(Project.find()).runtime.get(ARCH, [])
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert load_builds(Project.find()).requires.of(ARCH)["trivial"] == ["bash"]
    assert xcraft("build", "--ids")[0] == 0
    assert "bash" in load_lock(Project.find()).runtime[ARCH]


def should_check_each_snapshot_once_with_its_own_metadata(root: Path, tmp_path: Path) -> None:
    # like those of two projects: the broken one, made first, is not checked with the newer metadata of the other, which
    # the dnf cache shared by the containers keeps
    project = Project.find()
    snapshots = {}
    for snapshot, base, build in (("broken", "toyrun-1", ["toyrun-bin-2"]), ("other", "toyrun-2", [])):
        snapshots[snapshot] = [LocalRepo(project, tmp_path / snapshot / repo) for repo in ("base", "build")]
        for repo, names in zip(snapshots[snapshot], ([base], build), strict=True):
            repo.reset(extra_upstream=False)
            for name in names:
                localrepo.link(TOYS / ARCH / f"{name}-1.noarch.rpm", repo.path / f"{name}-1.noarch.rpm")
            repo.index()
    _check_installable(project, [repo.path for repo in snapshots["other"]])
    checked = project.log("_snapshot").stat().st_mtime_ns
    _check_installable(project, [repo.path for repo in snapshots["other"]])
    assert project.log("_snapshot").stat().st_mtime_ns == checked
    with pytest.raises(BuildError, match="not self-contained"):  # toyrun-bin 2 needs toyrun 2
        _check_installable(project, [repo.path for repo in snapshots["broken"]])
    # nor with the result of another architecture: a noarch package needing one of x86_64 only
    native = []
    for name, arch, needs in (("provider", "x86_64", "provides"), ("needing", "noarch", "requires")):
        pkgid, version = hashlib.sha256(name.encode()).hexdigest(), '<version epoch="0" ver="1" rel="1"/>'
        primary = (
            f'<package type="rpm"><name>{name}</name><arch>{arch}</arch>{version}'
            f'<checksum type="sha256" pkgid="YES">{pkgid}</checksum><location href="{name}.rpm"/>'
            f'<format><rpm:{needs}><rpm:entry name="provider"/></rpm:{needs}></format></package>'
        )
        other = f'<package pkgid="{pkgid}" name="{name}" arch="{arch}">{version}</package>'
        repodata.write(repo := tmp_path / "native" / name, {f"{name}.rpm": (primary, other, other)})
        native.append(repo)
    _check_installable(Project.at(root, "x86_64_v2"), native)
    with pytest.raises(BuildError, match="not self-contained"):
        _check_installable(Project.at(root, "aarch64"), native)


def should_plan_again_the_packages_of_ours_a_build_comes_to_need(root: Path) -> None:
    # trivial, which with-deps is built against, comes to need /usr/bin/toyrun, by its script, which rpm finds: provided
    # upstream by toyrun-bin, a name of ours too, which with-deps is built against once it is recorded
    write_spec(root, "toyrun-bin", files="/usr/bin/toyrun")
    needs_toyrun(root)
    lock = (root / "xcraft.lock").read_text()
    assert Project.find().deps["with-deps"] == {"trivial"}
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "with-deps: it now needs toyrun-bin, not planned: replanning" in output
    assert [line.split(" in ")[0] for line in results(output) if line.startswith("✓")] == [
        "✓ trivial built",
        "✓ toyrun-bin built",
        "✓ with-deps built",
    ]
    # or when with-deps is cached already, with the key it has once trivial is recorded
    for name in ["trivial", "toyrun-bin"]:
        shutil.rmtree(next(root.glob(f".xcraft/cache/builds/*/*/{name}")))
    (root / "xcraft.builds").unlink()
    (root / "xcraft.lock").write_text(lock)
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "toyrun-bin: now needed by the packages of the plan" in output
    assert [line.split(" in ")[0] for line in results(output)] == [
        "✓ trivial built",
        "✓ toyrun-bin built",
        "1 built, 2 cached",
    ]


def should_not_plan_again_with_the_packages_edited_since_the_start(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # with-deps, planned again once trivial is built, as in the test above, edited before it is
    needs_toyrun(root)
    write_spec(root, "toyrun-bin", files="/usr/bin/toyrun")
    spec = root / "base/with-deps/with-deps.spec"
    queue = progress.queue

    @contextlib.contextmanager
    def edited(project: Project) -> Generator[None]:
        with queue(project):
            yield
        if "# changed" not in spec.read_text():  # after the first plan
            spec.write_text(f"{spec.read_text()}# changed\n")

    monkeypatch.setattr(progress, "queue", edited)
    code, output = xcraft("build", "with-deps")
    assert code == 1, output
    assert "with-deps: it now needs toyrun-bin, not planned: replanning" in output
    assert "with-deps changed since the builds started, so they must be built again" in output


def should_build_first_what_a_build_waits_for_of_ours(root: Path) -> None:
    # trivial, which with-deps is built against, needs /usr/bin/xtool, which only xtool, of ours, provides: waiting for
    # it, which the builds installing trivial need first
    needs_xtool(root)
    # found by the build of trivial, which does not need it
    assert xcraft("build", "trivial")[0] == 0
    code, output = xcraft("build", "with-deps", "--dry-run")
    assert code == 0, output
    assert output.splitlines() == ["build    xtool", "build    with-deps", "2 to build, 1 cached"]
    # or once trivial is built, in the same run
    shutil.rmtree(root / ".xcraft/cache/builds")
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "with-deps: it now needs xtool, not planned: replanning" in output
    assert [line.split(" in ")[0] for line in results(output) if line.startswith("✓")] == [
        "✓ trivial built",
        "✓ xtool built",
        "✓ with-deps built",
    ]


def should_build_against_one_of_several_packages_of_ours_a_build_waits_for(root: Path) -> None:
    # trivial misses /usr/bin/xtool, which ytool provides too: not planned, as it is not up to xcraft to choose, but
    # used once built, before with-deps, which installs trivial
    needs_xtool(root)
    write_spec(root, "ytool", files="/usr/bin/ytool")
    spec = root / "base/ytool/ytool.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nProvides: /usr/bin/xtool"))
    assert xcraft("build", "trivial")[0] == 0
    # xtool, longer to build by a former build, comes first
    (former := Project.find().state / f"cache/builds/former/{ARCH}/xtool/key/build.log").parent.mkdir(parents=True)
    former.write_text("real\t3m0.000s\n")
    code, output = xcraft("build", "xtool", "with-deps", "--jobs", "1")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == [
        "✓ xtool built",
        "✓ with-deps built",
        "2 built, 1 cached",
    ]


def should_defer_recording_until_what_is_required_is_built(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    # trivial requires what xtool, of ours, provides: recorded once xtool is built, without the problem of dnf
    (root / "base/xtool").mkdir()
    (root / "base/xtool/xtool.spec").write_text(
        "Name: xtool\nVersion: 1.0\nRelease: 1%{?dist}\nSummary: A tool\nLicense: MIT\nBuildArch: noarch\n"
        "Provides: xtool-core\n%description\nA tool.\n%install\nmkdir -p %{buildroot}/usr/share/xtool\n"
        "touch %{buildroot}/usr/share/xtool/core\n%files\n/usr/share/xtool\n"
    )
    # and another package, unrelated
    (root / "base/other").mkdir()
    (other := root / "base/other/other.spec").write_text(
        "Name: other\nVersion: 1.0\nRelease: 1%{?dist}\nSummary: Another\nLicense: MIT\nBuildArch: noarch\n"
        "%description\nAnother.\n%install\nmkdir -p %{buildroot}/usr/share/other\n%files\n/usr/share/other\n"
    )
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nRequires: xtool-core"))
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        code, output = xcraft("build", "trivial", "other")
    assert code == 0, output
    # recorded once xtool is built, by whatever builds it, and the lock unchecked until then
    assert "the dependencies rpm generated for trivial are recorded once xtool, which it needs, is built" in caplog.text
    warning = (
        "warning: couldn't check the dependencies of trivial: missing build of xtool\n"
        "         xcraft.builds may be out of date\n"
    )
    # without a remote storage, nothing to fetch: xtool to build, then trivial to check
    assert f"{warning}hint: xcraft build xtool trivial\n" in output
    assert "cannot record" not in output
    # and before a push, from what the build kept, without resolving it again
    code, output = xcraft("build", "--ids", "--locked")
    assert code == 0, output
    assert f"{warning}hint: xcraft build xtool trivial\n" in output
    # with one, xtool to fetch, as it is not a development build
    config = (root / "xcraft.toml").read_text()
    (root / "xcraft.toml").write_text(config + REMOTE[REMOTE.index("[remote.main]") : REMOTE.index("[publish]")])
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert f"{warning}hint: xcraft fetch builds xtool\n      xcraft build trivial\n" in output
    # with --final, which fetching the packages under development needs too
    code, output = xcraft("build", "--ids", "--final")
    assert code == 0, output
    assert f"{warning}hint: xcraft fetch builds --final xtool\n      xcraft build --final trivial\n" in output
    (root / "xcraft.toml").write_text(config)
    # not resolved again by the new builds of other packages, while xtool has no build
    (recorded,) = (root / ".xcraft/cache/builds").glob("*/*/trivial/*/rpm-deps.json")
    resolved = recorded.stat().st_mtime_ns
    other.write_text(f"# changed\n{other.read_text()}")
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        code, output = xcraft("build", "other")
    assert code == 0, output
    assert "recorded once xtool" in caplog.text
    assert recorded.stat().st_mtime_ns == resolved
    assert "couldn't check" not in output  # trivial, not built nor fetched by this run
    # xtool built alone, which resolves trivial again: what it kept before put back, as after fetching xtool, which
    # resolves nothing: resolved again by xcraft build --ids, rather than to check, even with --locked
    waiting = recorded.read_text()
    assert xcraft("build", "xtool")[0] == 0
    recorded.write_text(waiting)
    code, output = xcraft("build", "--ids", "--locked")
    assert code == 0, output
    assert "couldn't check" not in output
    assert "hint" not in output
    assert recorded.read_text() != waiting
    # once checked, nothing to say
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "couldn't check" not in output
    assert load_builds(Project.find()).requires.of(ARCH).get("trivial") is None  # what it requires, declared
    # waiting for what no package of ours provides anymore: the capability named
    recorded.write_text(waiting)
    shutil.rmtree(root / "base/xtool")
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "warning: couldn't check the dependencies of trivial: no known provider of xtool-core\n" in output


def should_name_the_changed_packages_without_builds_before_a_push(root: Path) -> None:
    commit_base(root)
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(f"# changed\n{spec.read_text()}")
    # and a package of another architecture only, named on it alone, with the architecture: x86_64 for x86_64_v2
    other = next(p.arch for p in Project.find().all_platforms() if p.arch != ARCH)
    write_spec(root, "elsewhere")
    (elsewhere := root / "base/elsewhere/elsewhere.spec").write_text(
        elsewhere.read_text().replace("BuildArch: noarch\n", f"ExclusiveArch: {other.removesuffix('_v2')}\n")
    )
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    # with-deps, built against trivial, left to CI, unnamed
    assert output.endswith(
        "hint: the dependencies of trivial in xcraft.builds may be out of date: "
        "use xcraft build trivial to update them\n"
    ), output
    code, output = xcraft("build", "--ids", "--arch", other)
    assert code == 0, output
    assert (
        "hint: the dependencies of elsewhere, trivial in xcraft.builds may be out of date: "
        f"use xcraft build --arch {other} elsewhere trivial to update them\n"
    ) in output
    # trivial built: with-deps left to CI, nothing to say
    assert xcraft("build", "trivial")[0] == 0
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "hint" not in output


def should_compare_what_the_cached_builds_kept_with_the_lock_before_a_push(root: Path) -> None:
    assert xcraft("build", "with-deps")[0] == 0
    # checked by the build: quiet
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "warning" not in output
    # an entry the build did not find, like after restoring an older xcraft.builds
    assert xcraft("lock", "--set", "with-deps", "--requires", "bash") == (0, "")
    warning = (
        "warning: the dependencies recorded for with-deps in xcraft.builds\n"
        f"         differ from those of its cached build on {ARCH}\n"
        "hint: update them with xcraft build with-deps\n"
    )
    for locked in ([], ["--locked"]):
        code, output = xcraft("build", "--ids", *locked)
        assert code == 0, output
        assert warning in output
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert load_builds(Project.find()).requires.of(ARCH).get("with-deps", []) == []
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "warning" not in output
    # what a build kept in another context proves nothing: quiet
    assert xcraft("lock", "--set", "with-deps", "--requires", "bash") == (0, "")
    (kept,) = (root / ".xcraft/cache/builds").glob(f"*/{ARCH}/with-deps/*/rpm-deps.json")
    kept.write_text(json.dumps(json.loads(kept.read_text()) | {"context": "other", "base": "other"}))
    code, output = xcraft("build", "--ids")
    assert code == 0, output
    assert "warning" not in output


def should_say_once_what_the_commands_of_locked_fix(root: Path) -> None:
    assert xcraft("build", "with-deps")[0] == 0
    # a script of bash: trivial requires it, which changes the upstream packages published, and the build ID of
    # with-deps, built against it
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text()
        .replace('echo "hello" > hello.txt', 'printf "#!/bin/bash\\necho hello\\n" > hello.txt')
        .replace("cp %{name}-%{version}/hello.txt", "install -m 755 %{name}-%{version}/hello.txt")
    )
    buildid.update(Project.find())
    code, output = xcraft("build", "with-deps", "--locked")
    assert code == 1, output
    assert "  The generated requirements of trivial resolve to:\n    now: bash\n" in output
    # what follows, which xcraft build --ids makes after the commands, said once
    assert "but --locked forbids" not in output.split("error: xcraft.builds is out of date")[1], output
    commands = output.split("with:\n")[-1].splitlines()
    assert commands == [f"  xcraft lock --arch {ARCH} --set trivial --requires bash", "  xcraft build --ids"], output
    for command in commands:
        assert xcraft(*command.split()[1:])[0] == 0
    code, output = xcraft("build", "with-deps", "--locked")
    assert code == 0, output


def should_keep_the_build_mode_in_the_recovery_commands(root: Path) -> None:
    # trivial requires what xtool, of ours, provides, which has no build
    write_spec(root, "xtool", files="/usr/share/xtool/core")
    (xtool := root / "base/xtool/xtool.spec").write_text(
        xtool.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nProvides: xtool-core")
    )
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nRequires: xtool-core"))
    for command in (["build", "trivial"], ["build", "--ids"]):
        code, output = xcraft(*command, "--dev", "feature")
        assert code == 0, output
        assert "hint: xcraft build --dev feature xtool trivial\n" in output


def should_record_requirements_as_soon_as_they_resolve(root: Path, caplog: pytest.LogCaptureFixture) -> None:
    # trivial, of dynamic BuildRequires, whose script requires tcl, recorded at once, while trivial-extra, of the same
    # build, requires what xtool, of ours, provides, recorded once xtool is built: the builds against trivial get tcl
    # before
    (root / "base/xtool").mkdir()
    (root / "base/xtool/xtool.spec").write_text(
        "Name: xtool\nVersion: 1.0\nRelease: 1%{?dist}\nSummary: A tool\nLicense: MIT\nBuildArch: noarch\n"
        "Provides: xtool-core\n%description\nA tool.\n%install\nmkdir -p %{buildroot}/usr/share/xtool\n"
        "touch %{buildroot}/usr/share/xtool/core\n%files\n/usr/share/xtool\n"
    )
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text()
        .replace("%prep", "%generate_buildrequires\necho zlib-ng-compat-devel\n\n%prep")
        .replace('echo "hello" > hello.txt', 'printf "#!/usr/bin/tclsh\\nputs hello\\n" > hello.tcl')
        .replace("cp %{name}-%{version}/hello.txt %{buildroot}/usr/share/%{name}/",
                 "install -m 755 %{name}-%{version}/hello.tcl %{buildroot}/usr/share/%{name}/\n"
                 "touch %{buildroot}/usr/share/%{name}/extra")
        .replace("%files\n/usr/share/%{name}/hello.txt",
                 "%package extra\nSummary: Extra\nRequires: xtool-core\n%description extra\nExtra.\n"
                 "%files extra\n/usr/share/%{name}/extra\n\n%files\n/usr/share/%{name}/hello.tcl")
    )  # fmt: skip
    buildid.update(Project.find())  # the build IDs of the changed spec, --locked checks before building
    code, output = xcraft("build", "trivial", "--locked")
    assert code == 1
    # those of the architecture of the host only, with the command recording them
    shown = "  The dynamic BuildRequires of trivial:\n    now: zlib-ng-compat-devel\n"
    assert f"✗ trivial: xcraft.builds is out of date on {ARCH}\n{shown}" in output
    command = f"xcraft lock --arch {ARCH} --set trivial --buildrequires zlib-ng-compat-devel"
    error = "error: xcraft.builds is out of date for 1 package, which --locked forbids: trivial"
    # the commands after the error
    hint = "hint: record them, then update the build IDs and the lock, with:"
    assert output.index(error) < output.index(hint) < output.index(f"  {command}\n  xcraft build --ids\n"), output
    assert load_builds(Project.find()).buildrequires.of(ARCH) == {}  # not written
    assert xcraft(*command.split()[1:]) == (0, "")
    assert load_builds(Project.find()).buildrequires.of(ARCH) == {"trivial": ["zlib-ng-compat-devel"]}
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert load_builds(Project.find()).buildrequires.of(ARCH) == {"trivial": ["zlib-ng-compat-devel"]}
    assert (
        "the dependencies rpm generated for trivial-extra are recorded once xtool, which it needs, is built"
        in caplog.text
    )
    # the binary package waiting, rather than trivial, recorded
    assert (
        "warning: couldn't check the dependencies of trivial-extra, built by trivial: missing build of xtool" in output
    )
    assert load_builds(Project.find()).requires.of(ARCH) == {"trivial": ["tcl"]}
    assert "tcl" in resolution.resolve(Project.find()).buildroots["with-deps"]
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert xcraft("build", "with-deps", "--locked")[0] == 0


def should_record_binaries_named_with_their_releases(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # a binary package named with its version-release, with a requirement rpm generates, of a script
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text()
        .replace("%description\n", "%description\nTrivial.\n\n%package -n trivial-rel_%{version}_%{release}\n"
                 "Summary: Named with its release\n\n%description -n trivial-rel_%{version}_%{release}\n", 1)
        .replace('echo "hello" > hello.txt',
                 'echo "hello" > hello.txt\nprintf "#!/usr/bin/tclsh\\nputs hi\\n" > hi.tcl')
        .replace("cp %{name}-%{version}/hello.txt %{buildroot}/usr/share/%{name}/",
                 "cp %{name}-%{version}/hello.txt %{buildroot}/usr/share/%{name}/\n"
                 "install -m 755 %{name}-%{version}/hi.tcl %{buildroot}/usr/share/%{name}/")
        .replace("%changelog", "%files -n trivial-rel_%{version}_%{release}\n/usr/share/%{name}/hi.tcl\n\n%changelog")
    )  # fmt: skip
    # and one with the digit of its release in its name, without %dist: not named after it
    write_spec(root, "libfoo1")
    libfoo = root / "base/libfoo1/libfoo1.spec"
    libfoo.write_text(libfoo.read_text().replace("Release: 1%{?dist}", "Release: 1%{?autorev}"))
    # both builds ending together, trivial taken first: the upstream tcl its binary requires is locked before libfoo1
    # is checked, which resolves with it
    monkeypatch.setattr(
        scheduler,
        "wait",
        lambda running, **_: (sorted(wait(running)[0], key=lambda f: running[f].name != "trivial"), set()),
    )
    code, output = xcraft("build", "--jobs", "2", "trivial", "libfoo1")
    assert code == 0, output
    assert load_builds(Project.find()).requires.of(ARCH) == {"trivial-rel_1.0_1.xcpng8.99": ["tcl"]}
    assert [p.name for p in root.glob(".xcraft/cache/builds/*/*/libfoo1/*/RPMS/*/*.rpm")] == [
        "libfoo1-1.0-1+b1.noarch.rpm"
    ]
    # and recorded again, from a recording of before, of a version without them
    for recording in root.glob(".xcraft/cache/builds/*/*/trivial/*/rpm-deps.json"):
        old = json.loads(recording.read_text())
        recording.write_text(json.dumps({"context": old["context"], "requires": {}, "provides": {}}))
    builds = load_builds(Project.find())
    builds.requires = Recorded()
    save_builds(Project.find(), builds)
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert output.endswith("\n1 cached\n")
    assert load_builds(Project.find()).requires.of(ARCH) == {"trivial-rel_1.0_1.xcpng8.99": ["tcl"]}


def should_keep_recordings_when_a_dependent_is_rebuilt(root: Path) -> None:
    # what trivial recorded, with the former build of with-deps there, which it does not resolve to: recorded as it is,
    # rather than resolved again; with-deps records its own when built
    assert xcraft("build")[0] == 0
    (recorded,) = (root / ".xcraft/cache/builds").glob("*/*/trivial/*/rpm-deps.json")
    resolved = recorded.stat().st_mtime_ns
    edit_spec = root / "base/with-deps/with-deps.spec"
    edit_spec.write_text(f"# changed\n{edit_spec.read_text()}")
    code, output = xcraft("build")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == ["✓ with-deps built", "1 built, 1 cached"]
    assert recorded.stat().st_mtime_ns == resolved
    assert len(list((root / ".xcraft/cache/builds").glob("*/*/with-deps/*/rpm-deps.json"))) == 2


def resolutions() -> set[Path]:
    """Return the cached resolutions of the project, of all the architectures."""
    return set(Project.find().state.glob("cache/resolved/*/*.json"))


def resolved_again(monkeypatch: pytest.MonkeyPatch, *, new_process: bool = True) -> resolution.Resolved:
    """Return what the build roots of the project resolve to, prepared again, in a new process, or in this one, with
    what it read already.
    """
    if new_process:
        monkeypatch.setattr(resolution, "_resolved", {})
    resolution.prepare(project := Project.find())
    return resolution.resolve(project)


def should_resolve_build_roots_again_when_upstream_requires_our_version(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # upstream toyrun-bin, published, requires toyrun = 2-1: ours, while of that version, or else the upstream one
    write_spec(root, "toyrun")
    spec = root / "base/toyrun/toyrun.spec"
    spec.write_text(spec.read_text().replace("Version: 1.0", "Version: 2").replace("Release: 1%{?dist}", "Release: 1"))
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["toyrun-bin"]\n')
    lock = load_lock(Project.find())
    lock.sources["toyrun"] = "2-1"
    save_lock(Project.find(), lock)
    assert "toyrun" not in resolved_again(monkeypatch).runtime
    spec.write_text(spec.read_text().replace("Version: 2", "Version: 3"))
    # resolved again, as toyrun-bin refers to its version
    assert "toyrun" in resolved_again(monkeypatch).runtime


VERSIONED = "trivial >= 1.0-2.xcpng8.99"
REQUIRED = ("BuildRequires: trivial", f"BuildRequires: {VERSIONED}")


@pytest.mark.parametrize(
    ("required", "published", "errors", "new_process"),
    [
        pytest.param(REQUIRED, "", "errors", True, id="build requirement"),
        pytest.param(("BuildArch: noarch", f"BuildArch: noarch\nRequires: ({VERSIONED} or no)"), "", "runtime_errors",
                     True, id="rich dependency"),
        pytest.param(("", ""), f'\n[publish]\nextra = ["{VERSIONED}"]\n', "runtime_errors", True, id="published"),
        pytest.param(REQUIRED, "", "errors", False, id="same process"),
    ],
)  # fmt: skip
def should_resolve_build_roots_again_when_a_required_version_changes(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    required: tuple[str, str],
    published: str,
    errors: str,
    *,
    new_process: bool,
) -> None:
    # what requires a version of trivial it does not have resolves again for another release: on all the
    # architectures at once, also when the process read the resolution of the former release already
    spec = root / "base/with-deps/with-deps.spec"
    spec.write_text(spec.read_text().replace(*required))
    (root / "xcraft.toml").write_text(f"{TOML}{published}")
    assert getattr(resolved_again(monkeypatch), errors)
    trivial = root / "base/trivial/trivial.spec"
    trivial.write_text(trivial.read_text().replace("Release: 1%{?dist}", "Release: 3%{?dist}"))
    shown: list[str] = []
    activity = resolution.activity

    def recorded(show: str) -> object:
        shown.append(show)
        return activity(show)

    monkeypatch.setattr(resolution, "activity", recorded)
    assert not getattr(resolved_again(monkeypatch, new_process=new_process), errors)
    arches = ", ".join(p.arch for p in Project.find().all_platforms())
    assert [s for s in shown if s.startswith("resolving the build roots of ")] == [
        f"resolving the build roots of {arches}, and what is published"
    ]


def should_resolve_failed_resolutions_again_in_new_processes(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # the repositories, or the upstream copies, which the key does not cover, may have what it missed since: but not
    # while the process runs
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["{VERSIONED}"]\n')
    assert resolved_again(monkeypatch).runtime_errors
    cached = resolutions()
    run = resolution._run
    monkeypatch.setattr(resolution, "_run", lambda *_, **__: pytest.fail("resolved again"))
    assert resolved_again(monkeypatch, new_process=False).runtime_errors
    runs: list[str] = []
    monkeypatch.setattr(resolution, "_run", lambda project, *a, **k: runs.append(project.arch) or run(project, *a, **k))
    assert resolved_again(monkeypatch).runtime_errors
    assert runs
    assert resolutions() == cached


def should_keep_the_build_roots_of_former_releases(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # another release of trivial resolves the build roots again, which dnf may resolve otherwise with it: but not when
    # it gets back to the former one
    resolved_again(monkeypatch)
    cached = resolutions()
    trivial = root / "base/trivial/trivial.spec"
    trivial.write_text(trivial.read_text().replace("Release: 1%{?dist}", "Release: 2%{?dist}"))
    runs: list[str] = []
    run = resolution._run
    monkeypatch.setattr(resolution, "_run", lambda project, *a, **k: runs.append(project.arch) or run(project, *a, **k))
    resolved_again(monkeypatch)
    assert runs
    trivial.write_text(trivial.read_text().replace("Release: 2%{?dist}", "Release: 1%{?dist}"))
    monkeypatch.setattr(resolution, "_run", lambda *_, **__: pytest.fail("resolved again"))
    # nor the RPMs of the root fetched, nor its rpmdb made, which only resolving needs
    rpmdbs = root / ".xcraft/cache/rpmdb"
    shutil.rmtree(rpmdbs, ignore_errors=True)
    monkeypatch.setattr(pinned, "repository", lambda *_, **__: pytest.fail("RPMs of the root fetched"))
    resolved_again(monkeypatch)
    assert cached < resolutions()
    assert not rpmdbs.exists()


def should_keep_resolutions_when_their_packages_get_pinned(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # bc, needed but not locked: locked, then its binary packages pinned, which resolves nothing again
    resolved_again(monkeypatch)
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("%description", "BuildRequires: bc\n%description", 1))
    assert "bc" in resolved_again(monkeypatch).buildroots["trivial"]
    assert "bc" in load_lock(Project.find()).binaries[ARCH]
    monkeypatch.setattr(resolution, "_run", lambda *_, **__: pytest.fail("resolved again"))
    resolved_again(monkeypatch)


def should_keep_build_roots_when_a_version_has_epoch_0(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # with-deps requires the version of trivial, of epoch 0, which dnf leaves out of what it resolves
    trivial = root / "base/trivial/trivial.spec"
    trivial.write_text(trivial.read_text().replace("Version: 1.0", "Epoch: 0\nVersion: 1.0"))
    spec = root / "base/with-deps/with-deps.spec"
    spec.write_text(spec.read_text().replace("BuildRequires: trivial", "BuildRequires: trivial >= 0:1.0"))
    assert "with-deps" not in resolved_again(monkeypatch).errors
    monkeypatch.setattr(resolution, "_run", lambda *_, **__: pytest.fail("resolved again"))
    assert "with-deps" not in resolved_again(monkeypatch).errors


def should_reject_an_image_when_a_base_package_is_not_in_the_repositories(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # like a base image with a package of a repository not configured: the checks of the image would reject it, unpinned
    project = Project.find()
    base = resolution.base_packages(project)
    monkeypatch.setattr(resolution, "base_packages", lambda _: [*base, "not-in-the-repositories"])
    # resolved again: the base image is in the keys of the resolutions by reference, and of those the tests share
    shutil.rmtree(project.state / "cache/resolved", ignore_errors=True)
    monkeypatch.setattr(resolution, "_resolved", {})
    monkeypatch.setattr(resolution, "_run", getattr(resolution._run, "__wrapped__", resolution._run))
    with pytest.raises(
        ResolutionError, match="not in the repositories, in the locked version: not-in-the-repositories"
    ):
        resolution.resolve_image(project)


def should_pin_the_host_image_when_the_project_is_of_other_architectures(root: Path) -> None:
    # the image of the host parses the specs, and indexes the repositories, natively
    foreign = "linux/arm64" if ARCH == "x86_64_v2" else "linux/amd64/v2"
    (root / "xcraft.toml").write_text(TOML.replace('["linux/amd64/v2", "linux/arm64"]', f'["{foreign}"]'))
    # with a build root of packages the image does not have
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: toyrun"))
    for _ in (1, 2):  # from its lock too
        resolution.prepare(project := Project.find())
    native = project.on_host()
    lock = load_lock(project)
    assert "toyrun" in lock.roots.of(project.arch)["trivial"]
    # none of the host's
    assert not any(lock.roots.of(native.arch).values())
    assert native.arch not in {p.arch for p in project.all_platforms()}
    assert lock.image[native.arch]
    # and of its side images, which sign and lint natively
    assert lock.binaries[native.arch].keys() == {
        *lock.image[native.arch],
        *lock.sign[native.arch],
        *lock.lint[native.arch],
    }
    # kept by xcraft clean --shared
    images = container.checkout_images(project)
    assert container.image_tag(native) in images
    assert len([tag for tag in images if tag.startswith(f"{container.side_name('lint')}:")]) == 2  # of both
    assert pinned.ident(pinned.pins(native)) in container.checkout_repositories(project)


def should_lock_the_packages_only_the_host_has(root: Path) -> None:
    foreign = "linux/arm64" if ARCH == "x86_64_v2" else "linux/amd64/v2"
    toml = TOML.replace('["linux/amd64/v2", "linux/arm64"]', f'["{foreign}"]')
    (root / "xcraft.toml").write_text(
        toml.replace("gpgcheck = false", f'gpgcheck = false\narches = ["{os.uname().machine}"]')
    )
    resolution.lock_sources(Project.find(), ["toyrun"])
    assert load_lock(Project.find()).sources["toyrun"] == "2-1"


def should_rebuild_dependents_when_a_lock_update_changes_implicit_deps(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a script run by toyrun, upstream, which rpm generates a requirement on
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
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert load_builds(Project.find()).requires.of(ARCH)["trivial"] == ["toyrun"]
    assert lock_lines("--outdated", "toyrun") == (1, [LOCK_HEADER, "toyrun 1-1 2-1 toyrun", *TO_UPDATE])
    # nothing of an update which fails, like when a repository does once the versions are known
    files = {path: path.read_text() for path in (root / "xcraft.lock", root / "xcraft.builds")}
    with monkeypatch.context() as failing:

        def prepare(*_: object, **__: object) -> None:
            assert load_lock(Project.find()).sources["toyrun"] == "2-1"
            msg = "the repository failed"
            raise RuntimeError(msg)

        failing.setattr(resolution, "prepare", prepare)
        code, output = xcraft("lock", "--update", "toyrun")
    assert code == 1
    assert "the repository failed" in output
    assert {path: path.read_text() for path in files} == files
    # nor of one of an unknown package, known so once the image is prepared, with what it needs now
    config = (root / "xcraft.toml").read_text()
    (root / "xcraft.toml").write_text(config.replace('"bash", "bzip2"', '"bc", "bash", "bzip2"'))
    code, output = xcraft("lock", "--update", "no-such-package")
    assert code == 1
    assert "these packages aren't locked: no-such-package" in output
    assert {path: path.read_text() for path in files} == files
    (root / "xcraft.toml").write_text(config)
    # through trivial, with-deps was built against toyrun: its key changes
    updated = [LOCK_HEADER, "toyrun 1-1 2-1 toyrun", "updated the build IDs: with-deps +b1", "1 updated"]
    assert lock_lines("--update", "toyrun") == (0, updated)

    # trivial stays cached, but toyrun-bin has its interpreter now: with-deps is built against it
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == ["✓ with-deps built", "1 built, 1 cached"]
    # of the host, which may not be the first architecture, whose entries are shared
    assert load_builds(Project.find()).requires.of(ARCH)["trivial"] == ["toyrun-bin"]
    assert "toyrun-bin" in resolution.resolve(Project.find()).buildroots["with-deps"]
    assert xcraft("build", "with-deps", "--locked")[0] == 0


def should_report_the_health_of_the_host(root: Path) -> None:
    code, output = xcraft("doctor")
    assert code == 0, output
    assert output.startswith("✓ podman ")
    assert "✓ git: " in output
    # with the commands it runs, on whole lines however narrow the output
    for args in (["--debug", "doctor"], ["doctor", "--debug"]):
        cmd = [sys.executable, "-m", "xcraft", *args]
        output = subprocess.run(cmd, capture_output=True, text=True, check=True, env={**os.environ, "COLUMNS": "40"})
        podman = "podman info --format '{{.Version.Version}} {{.Host.Security.Rootless}}'"
        assert f"debug: running {podman}\n" in output.stderr


def should_apply_options_given_before_subcommands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # those of fetch and push apply to their subcommands too, given before them
    (tmp_path / "xcraft.toml").write_text(TOML)
    monkeypatch.setenv("XCRAFT_PROJECT", str(tmp_path))
    for args in (["fetch", "--arch", "sparc", "sources"], ["push", "--arch", "sparc", "builds"]):
        code, output = xcraft(*args)
        assert code == 1, output
        assert "sparc is not an architecture of the project" in output
    # those not for them are refused, rather than ignored, but from the environment
    for option, args in {
        "--key": ["push", "--key", "A" * 40, "sources"],
        "--from": ["push", "--from", "dev", "builds"],
        "--final": ["fetch", "--final", "sources"],
    }.items():
        code, output = xcraft(*args)
        assert code == 2, output
        assert f"Invalid value for {option}: not supported by" in " ".join(output.split())
    monkeypatch.setenv("XCRAFT_KEY", "A" * 40)
    code, output = xcraft("push", "--arch", "sparc", "sources")
    assert code == 1, output
    assert "sparc is not an architecture of the project" in output


def should_show_the_dependencies_and_dependents(root: Path) -> None:
    assert xcraft("graph", "with-deps") == (0, "with-deps\n└── trivial\n")
    assert xcraft("graph", "with-deps", "--flat") == (0, "trivial\nwith-deps\n")
    assert xcraft("graph", "trivial", "--dependents") == (0, "trivial\n└── with-deps\n")
    assert xcraft("graph", "trivial", "--dependents", "--flat") == (0, "with-deps\n")


def should_hint_at_the_macros_the_build_root_does_not_define(root: Path) -> None:
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("%install\n", "%install\n%py3_shebang_fix some/script\n", 1))
    code, output = xcraft("build", "trivial")
    assert code == 1, output
    hint = "hint: %py3_shebang_fix is not defined in the build root: a BuildRequires is missing, or under a %if"
    assert hint in " ".join(output.split())
    # braced, which bash quotes in its trace
    spec.write_text(spec.read_text().replace("%py3_shebang_fix", "%{py3_shebang_fix}", 1))
    code, output = xcraft("build", "trivial")
    assert code == 1, output
    assert hint in " ".join(output.split())


def should_show_the_end_of_the_log_when_a_step_fails(root: Path) -> None:
    # like in CI, where the log is out of reach
    with pytest.raises(container.ContainerError, match=r"_failing\.log, which ends with:\n  first\n  boom$"):
        container.run(Project.find(), "failing", "echo first; echo boom; false")


def should_clean_the_images_of_no_checkout(
    root: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Project.find()
    image = container.built_image(project)
    # its uses recorded in a volume of the test, once built, by a new process
    store = request.getfixturevalue("store")
    monkeypatch.setattr(container, "_existing", set())
    container.built_image(project)
    other = f"{container.BUILD_IMAGE}:other-{os.getpid()}"
    process.run(["podman", "tag", image, other])
    # but those of the checkout, and of the machine, of other checkouts; among which those the other tests tag
    # meanwhile
    listed = ["podman", "images", "--format", "{{.Repository}}:{{.Tag}}"]
    kept = {tag for tag in process.run(listed, capture=True).stdout.split() if tag != other}
    found = clean.other_images(kept | container.checkout_images(project))
    assert other in found
    assert image not in found
    # nor of an image used recently, like by another checkout: this one, by this process
    retention = clean.Retention(time.time() - 86400)
    assert other not in clean.other_images(kept, retention)
    # but used long ago, then again, by a new process
    image_id = process.run(["podman", "image", "inspect", "--format", "{{.Id}}", image], capture=True).stdout.strip()
    os.utime(store / container.IMAGE_USE / image_id, (0, 0))
    assert other in clean.other_images(kept, retention)
    monkeypatch.setattr(container, "_existing", set())
    container.built_image(project)
    assert other not in clean.other_images(kept, retention)
    assert clean.remove_images([other]) == [other]
    assert process.run(["podman", "image", "exists", image], check=False).returncode == 0


def should_clean_the_images_xcraft_built_which_lost_their_tag(root: Path, tmp_path: Path) -> None:
    image = container.built_image(Project.find())
    (tmp_path / "Containerfile").write_text(f"FROM {image}\nRUN true\n")
    build = ["podman", "build", "--quiet", "--security-opt", "label=disable"]
    # without a tag, like one replaced by a new image of the same tag, and another, not of xcraft: without the label it
    # would inherit from the image of xcraft it is built from
    untagged = process.run([*build, "--label", container.IMAGE_LABEL, str(tmp_path)], capture=True).stdout.strip()
    (tmp_path / "Containerfile").write_text(f"FROM {image}\nRUN true\nRUN true\n")
    unlabelled = [*build, "--unsetlabel", container.IMAGE_LABEL, str(tmp_path)]
    foreign = process.run(unlabelled, capture=True).stdout.strip()
    try:
        found = clean.untagged_images()
        assert untagged in found
        assert foreign not in found
        # without a date of use, like one an xcraft of before built, kept until a cleanup dates it
        assert untagged not in clean.untagged_images(clean.Retention(time.time() - 86400))
        assert clean.remove_images([untagged]) == [untagged]
        assert process.run(["podman", "image", "exists", image], check=False).returncode == 0
    finally:
        process.run(["podman", "rmi", untagged, foreign], check=False, capture=True)


def should_refuse_builds_when_pinned_packages_have_other_contents(root: Path) -> None:
    assert xcraft("build", "trivial")[0] == 0
    project = Project.find()
    lock = load_lock(project)
    pin = lock.binaries[ARCH]["bash"]
    # other contents than the repositories have, of the same version: kept by the builds, which fail
    lock.binaries[ARCH]["bash"] = pin.model_copy(update={"sha256": "0" * 64})
    save_lock(project, lock)
    code, output = xcraft("build", "trivial")
    assert code == 1
    assert f"bash-{pin.evr}.{pin.arch}: the repositories have other contents, {pin.sha256}, than pinned" in output
    assert f"xcraft lock --update {pin.source} pins them" in output
    assert load_lock(project).binaries[ARCH]["bash"].sha256 == "0" * 64
    # until pinned again, on purpose
    code, output = xcraft("lock", "--update", "bash")
    assert code == 0, output
    assert load_lock(project).binaries[ARCH]["bash"] == pin
    assert "updated checksums without changing versions: bash" in output
    # a version the repositories do not have anymore, which the builds would pin again otherwise, as the lock does
    # not have it
    lock = load_lock(project)
    lock.binaries[ARCH]["bash"] = pin.model_copy(update={"evr": "0:0-0"})
    save_lock(project, lock)
    with pytest.raises(
        container.ContainerError, match=rf"bash-0:0-0\.{pin.arch}: pinned, but in no repository anymore"
    ):
        pinned.repository(Project.find())


def should_build_distinct_images_for_pins_of_other_contents(root: Path, tmp_path: Path) -> None:
    # two RPMs of a package the base image does not have, of the same name, version and architecture, but other contents
    rpms = toypayloads(tmp_path, {"a": False, "b": False})
    repo = tmp_path / "repo"
    shutil.copytree(rpms / "a", repo)
    config = (root / "xcraft.toml").read_text().replace('"bash", "bzip2"', '"toypayload", "bash", "bzip2"')
    (root / "xcraft.toml").write_text(f'{config}\n[repos.payload]\nbaseurl = "file://{repo}/"\ngpgcheck = false\n')
    assert xcraft("build", "--ids")[0] == 0

    def payload() -> str:
        """Return the payload installed in the image, built with the layers of the cache of podman: those of the pins of
        the image only.
        """
        cat = ["podman", "run", "--rm", container.built_image(Project.find()), "cat", "/usr/share/toypayload"]
        return subprocess.run(cat, capture_output=True, text=True, check=True).stdout

    assert payload() == "a\n"
    # published again, pinned again on purpose
    shutil.rmtree(repo)
    shutil.copytree(rpms / "b", repo)
    code, output = xcraft("lock", "--update", "toypayload")
    assert code == 0, output
    assert "updated checksums without changing versions: toypayload" in output
    assert payload() == "b\n"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Give the test a store of pinned packages of its own, in a volume removed after it, and return its path."""
    monkeypatch.setattr(pinned, "VOLUME", volume := f"xcraft-pinned-test-{os.getpid()}-{time.monotonic_ns()}")
    monkeypatch.setattr(pinned, "_checked", set())
    try:
        yield pinned._store()
    finally:
        subprocess.run(["podman", "volume", "rm", "-f", volume], check=False, capture_output=True)


def should_parse_the_specs_with_the_image_pins_only(root: Path, store: Path) -> None:
    # a build root with a pin the image does not have
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: lzo-devel"))
    assert xcraft("build", "--ids")[0] == 0
    lock = load_lock(Project.find())
    pins = lock.binaries[ARCH]
    assert "lzo-devel" in pins
    # parsed again, once pinned
    shutil.rmtree(root / ".xcraft/cache/specs")
    assert xcraft("build", "--ids")[0] == 0
    # the pins of the images of all the architectures, whose rpmdbs are made of those of their roots
    stored = {path.name for path in (store / "rpms").glob("*/*.rpm")}
    images = {pinned.file_name(n, lock.binaries[arch][n]) for arch, names in lock.image.items() for n in names}
    assert stored <= images


def should_download_again_pinned_packages_damaged_in_the_store(root: Path, request: pytest.FixtureRequest) -> None:
    project = Project.find()
    downloaded = pinned.repository(project)
    store = request.getfixturevalue("store")  # of its own, with copies of those downloaded already
    for name, pin in pinned.pins(project).items():
        (rpm := store / "rpms" / pin.sha256 / pinned.file_name(name, pin)).parent.mkdir(parents=True)
        shutil.copy2(downloaded / rpm.name, rpm)
    repo = pinned.repository(project)
    pin = load_lock(project).binaries[ARCH]["bash"]
    stored = repo.parent.parent / "rpms" / pin.sha256 / pinned.file_name("bash", pin)
    # damaged in the store after it was checked, then in the repository used again, or in another one made of it
    for remade in (False, True):
        stored.chmod(0o644)
        with stored.open("ab") as f:
            f.write(b"damaged")
        pinned.forget()
        if remade:
            shutil.rmtree(repo)
        assert pinned.repository(project) == repo
        # downloaded again
        assert hashlib.sha256(stored.read_bytes()).hexdigest() == pin.sha256
    # or alone, without a repository, like for the upstream copy
    stored.chmod(0o644)
    stored.write_bytes(b"damaged")
    assert pinned.pinned_rpm("bash", pin) is None
    pinned.download(project, {"bash": pin})
    assert pinned.pinned_rpm("bash", pin) == stored
    pinned.forget()
    assert pinned.repository(project) == repo
    # missing in the repository, which two commands check at once, one after the other
    (repo / pinned.file_name("bash", pin)).unlink()
    pinned.forget()
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: pinned.repository(project), range(2))) == [repo, repo]
    assert hashlib.sha256((repo / pinned.file_name("bash", pin)).read_bytes()).hexdigest() == pin.sha256


@pytest.mark.usefixtures("root")
def should_clean_the_repositories_of_pins_no_checkout_uses(request: pytest.FixtureRequest) -> None:
    project = Project.find()
    used = {pinned.repository(project), pinned.repository(project, container._pins(project, "image"))}
    assert {repo.name for repo in used} <= container.checkout_repositories(project)
    store = request.getfixturevalue("store")  # of its own, once those of the checkout are used
    for repo, rpms in {"current": ["a", "b"], "old": ["b", "c"], "used": ["d"], ".partial.1": ["e"]}.items():
        (store / "repos" / repo).mkdir(parents=True)
        for rpm in rpms:
            (store / "rpms" / rpm).mkdir(parents=True, exist_ok=True)
            (store / "rpms" / rpm / f"{rpm}.rpm").write_bytes(b"x" * 8192)
            (store / "repos" / repo / f"{rpm}.rpm").hardlink_to(store / "rpms" / rpm / f"{rpm}.rpm")
    # of no repository, like the parts of downloads, one interrupted long ago, and one in progress
    for rpm in ("f", "g"):
        (store / "rpms" / rpm).mkdir()
        (store / "rpms" / rpm / f"{rpm}.rpm").write_bytes(b"x" * 8192)
    since = time.time() - 3600
    for path in ("repos/current", "repos/old", "repos/.partial.1", "rpms/e/e.rpm", "rpms/f/f.rpm"):
        os.utime(store / path, (since - 1, since - 1))
    others = pinned.other_repositories({"current"}, since)
    assert sorted(others) == [".partial.1", "old"]
    # but one used meanwhile, by another command, with the space it frees as the dry runs tell it
    os.utime(store / "repos/old")
    sizes, _ = freed_by(pinned.repositories_removal(others, since))
    removal, freed_sizes = pinned.remove_repositories(others, since)
    assert {what: [p.name for p in paths] for what, paths in removal.items()} == {
        "pinned repositories": [".partial.1", "e.rpm"],
        "pinned packages": ["f.rpm"],
    }
    assert freed_sizes == sizes
    assert sizes["pinned packages"] >= 8192
    assert sorted(p.name for p in (store / "repos").iterdir()) == ["current", "old", "used"]
    assert sorted(p.name for p in (store / "rpms").iterdir()) == ["a", "b", "c", "d", "g"]


def should_show_a_package_as_building_until_recorded(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # what rpm generated, recorded after the build container, still during the turn of the package, as xcraft status
    # shows it
    states = []
    record = scheduler.record_rpm_deps

    def recording(
        project: Project, names: list[str], keys: dict[str, str], *, quiet: bool = False, loose: bool = False
    ) -> bool:
        states.extend(progress.building(project, name) for name in names)
        return record(project, names, keys, quiet=quiet, loose=loose)

    monkeypatch.setattr(scheduler, "record_rpm_deps", recording)
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert states == [True, False]
    assert not progress.building(Project.find(), "trivial")


def should_show_the_status_during_a_build(root: Path) -> None:
    assert xcraft("build", "--dry-run")[0] == 0
    with (root / ".xcraft/lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # as a build does
        assert states() == {"trivial": "missing", "with-deps": "missing"}


def should_show_the_status_by_its_short_name(root: Path) -> None:
    assert xcraft("st") == xcraft("status")


def should_export_a_patchset_during_a_build(root: Path, tmp_path: Path) -> None:
    repo = tmp_path / "trivial"
    repo.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "upstream"], ["tag", "1.0"]):
        git(repo, *args)
    (repo / "fix").write_text("fix\n")
    git(repo, "add", "fix")
    git(repo, "commit", "-qm", "a fix")
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("%prep\n", "%prep\n%autopatch -p1\n"))
    with (root / ".xcraft/lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)  # as a build does
        # the package of the repository by its name, and its version from its spec only, without the lock
        code, output = xcraft("patchset", str(repo))
        assert code == 0, output
    assert output.startswith("trivial: patchset from 1.0, 1 added")
    assert (root / "base/trivial/0001-a-fix.patch").exists()


def should_lock_the_image_and_the_build_roots(root: Path) -> None:
    spec = root / "base/trivial/trivial.spec"
    original = spec.read_text()
    spec.write_text(original.replace("BuildArch: noarch", "BuildArch: noarch\nBuildRequires: lzo-devel"))
    assert xcraft("build", "--ids")[0] == 0
    lock = load_lock(Project.find())
    image = set(lock.image[ARCH])
    assert "glibc" in image
    # the upstream binary packages of the build roots, but the image's
    assert "lzo-devel" in lock.roots.shared["trivial"]
    assert not image & {*lock.roots.shared["trivial"], *lock.roots.shared.get("with-deps", [])}
    # without ccache, which only compilers get
    assert "ccache" not in lock.roots.shared["trivial"]
    # recorded again when they change, which --locked forbids
    spec.write_text(original)
    code, output = xcraft("build", "--dry-run", "--locked")
    assert code == 1
    assert "--locked forbids it: " in output
    assert "-roots.trivial lzo" in output
    assert xcraft("build", "--ids")[0] == 0
    assert "lzo" not in load_lock(Project.find()).roots.shared.get("trivial", [])


def should_not_install_from_the_pinned_packages_another_checkout_read_just_before(root: Path) -> None:
    def named(query: str) -> str:
        """Return the output of a dnf query of bc among the pinned packages, as if another one read them since."""
        project = Project.find()
        with project.tmp_dir("query") as work:
            script = (
                f"{container.DNF_LOCK} dnf -q --disablerepo='*' --enablerepo={pinned.REPO_ID} {query} >/work/found\n"
                "sudo find /var/cache/dnf -path '*/repodata/*' -exec touch -d '+1 hour' {} +"
            )
            container.run(project, "query", script, volumes=[f"{work}:/work"], install=True)
            return (work / "found").read_text()

    query = "repoquery --qf '%{name}' bc"
    assert xcraft("build", "--ids")[0] == 0
    assert named(query) == ""
    # of other pins, with bc
    (root / "xcraft.toml").write_text(f'{TOML}\n[publish]\nextra = ["bc"]\n')
    assert xcraft("build", "--ids")[0] == 0
    assert named(query) == "bc\n"


def should_drop_the_recordings_of_packages_removed_from_the_project(root: Path) -> None:
    gone = 'gone.requires."gone" = ["bash"]\ngone.aarch64.provides."gone" = ["zsh"]\ngone.buildrequires = ["bash"]\n'
    with builds_path(Project.find()).open("a") as f:
        f.write(f"\n# gone\n{gone}")
    assert xcraft("build", "--ids")[0] == 0
    assert "gone" not in builds_path(Project.find()).read_text()
