"""The dependencies the builds record in xcraft.builds, as --locked shows them, and xcraft lock --set records them."""

from __future__ import annotations

import itertools
from typing import TYPE_CHECKING

import pytest

from tests import xcraft
from xcraft.buildenv.buildlock import Builds, differences, load_builds, report_deferred, save_builds
from xcraft.buildenv.lock import Recorded
from xcraft.project import Project

if TYPE_CHECKING:
    from pathlib import Path


def should_say_how_the_dependencies_differ(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = Project.find()
    old = Builds(
        requires=Recorded(shared={"trivial": ["bash", "coreutils-single"]}),
        provides=Recorded(
            shared={"trivial": ["libbar-1.0.so.2()(64bit)", "libfoo-1.0.so.1()(64bit)", "libz.so.1()(64bit)"]}
        ),
    )
    new = Builds(
        requires=Recorded(shared={"trivial": ["bash", "python3"]}),
        buildrequires=Recorded(shared={"with-deps": ["zlib-ng-compat-devel"]}),
    )
    found = differences(project, old, new, {project.arch})
    assert [(d.package, d.arch) for d in found] == [("trivial", project.arch), ("with-deps", project.arch)]
    # the changes of the records, rather than of the package: its spec may declare what is no longer recorded
    assert found[0].lines == [
        "Packages satisfying generated requirements for trivial:",
        "  now: python3",
        "  no longer: coreutils-single",
        "Generated Provides to record for trivial:",
        "  no longer:",  # long: a line each
        "    libbar-1.0.so.2()(64bit)",
        "    libfoo-1.0.so.1()(64bit)",
        "    libz.so.1()(64bit)",
    ]
    # the values each binary package has now, in one command
    assert found[0].commands == {"trivial": ["--requires", "bash", "--requires", "python3", "--no-provides"]}
    assert found[1].lines == ["Dynamic BuildRequires for with-deps:", "  now: zlib-ng-compat-devel"]
    # nothing on the architectures not given
    assert differences(project, old, new, set()) == []
    # the commands quoted for the shells
    project.frozen = True
    save_builds(project, Builds(provides=Recorded(shared={"trivial": ["libfoo.so.1()(64bit)"]})), found=True)
    assert report_deferred()
    assert "--set trivial --provides 'libfoo.so.1()(64bit)'\n" in capsys.readouterr().err


def should_record_the_dependencies_of_each_architecture_in_any_order(root: Path) -> None:
    project = Project.find()
    first, other = project.first, next(p.arch for p in project.all_platforms() if p.arch != project.first)
    commands = [
        ["lock", "--arch", first, "--set", "trivial", "--requires", "bash", "--requires", "python3"],
        ["lock", "--arch", other, "--set", "trivial", "--requires", "bash"],
        ["lock", "--arch", first, "--set", "trivial", "--provides", "libfoo.so.1()(64bit)"],
        ["lock", "--arch", other, "--set", "trivial", "--provides", "libfoo.so.1()(64bit)"],
    ]
    entries = []
    for ordered in (commands, commands[::-1]):
        (root / "xcraft.builds").unlink(missing_ok=True)
        for command in ordered:
            assert xcraft(*command) == (0, "")
        builds = load_builds(project)
        entries.append((builds.requires, builds.provides))
    assert entries[0] == entries[1]
    requires, provides = entries[0]
    assert requires.of(first) == {"trivial": ["bash", "python3"]}
    assert requires.of(other) == {"trivial": ["bash"]}
    assert provides == Recorded(shared={"trivial": ["libfoo.so.1()(64bit)"]})  # the same on both: shared
    # none, on the other architecture only
    assert xcraft("lock", "--arch", other, "--set", "trivial", "--no-provides") == (0, "")
    assert load_builds(project).provides.of(other) == {"trivial": []}  # an override: none there
    assert load_builds(project).provides.of(first) == {"trivial": ["libfoo.so.1()(64bit)"]}


def should_refuse_what_lock_set_cannot_record(root: Path) -> None:
    for args, error in [
        (["--set", "nothing", "--requires", "bash"], "nothing is not a binary package of the project"),
        (["--set", "trivial", "--requires", "bash", "--no-requires"], "Choose either --requires or --no-requires"),
        (["--set", "trivial"], "With --set, specify --requires, --provides or --buildrequires"),
        (["--requires", "bash"], "Only valid with --set: --requires."),
        (["--update", "--arch", "aarch64"], "Remove --arch to update all architectures."),
        (["--outdated", "--arch", "aarch64"], "Remove --arch to check all architectures."),
        (
            ["--set", "trivial", "--update", "--no-requires"],
            "--set records dependencies for one package. Omit --update.",
        ),
    ]:
        code, output = xcraft("lock", *args)
        assert code == 2, output
        assert error in " ".join(output.replace("│", "").split()), output


@pytest.mark.parametrize(
    ("shared", "overrides", "found"),
    [
        ({"x": ["bash"]}, {"aarch64": {"x": ["glibc"]}}, {"x86_64_v2": ["python3"], "aarch64": ["bash"]}),
        ({"x": ["bash"]}, {}, {"x86_64_v2": ["python3"], "aarch64": ["bash"]}),  # only the first changes
        ({"x": ["bash"]}, {}, {"x86_64_v2": ["python3"], "aarch64": ["python3"]}),  # both change the same
        ({"x": ["bash"]}, {"aarch64": {"x": ["glibc"]}}, {"x86_64_v2": ["bash"], "aarch64": ["bash"]}),
        ({}, {}, {"x86_64_v2": [], "aarch64": ["bash"]}),
    ],
)
def should_set_the_values_of_each_architecture_in_any_order(
    shared: dict[str, list[str]], overrides: dict[str, dict[str, list[str]]], found: dict[str, list[str]]
) -> None:
    arches = list(found)
    before = Recorded(shared=shared, arches=overrides)
    # the commands the jobs of CI show: those of the architectures whose values differ
    commands = [(a, v) for a, v in found.items() if before.of(a).get("x", []) != v]
    results = []
    for ordered in itertools.permutations(commands):
        recorded = before.model_copy(deep=True)
        for arch, values in ordered:
            recorded.set_on(arch, "x86_64_v2", arches, "x", values)
        assert {a: recorded.of(a).get("x", []) for a in arches} == found
        # no override that the shared entry gives
        assert all(e.get("x") != recorded.shared.get("x", []) for e in recorded.arches.values() if "x" in e)
        results.append(recorded)
    assert all(r == results[0] for r in results)
