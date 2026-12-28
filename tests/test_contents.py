"""xcraft contents: the packages of the snapshot of the checkout, by set, and their changes."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from tests import ARCH, TOML, TOYS, commit_base, runner, xcraft
from xcraft.__main__ import app
from xcraft.buildenv import pinned
from xcraft.distribution import contents
from xcraft.process import sha256_of
from xcraft.project import Project

if TYPE_CHECKING:
    from pathlib import Path

ISO = 'installer = ["bash"]\npackages = ["bc"]\n'


def _requires(root: Path, name: str, requires: str) -> None:
    spec = root / f"base/{name}/{name}.spec"
    spec.write_text(spec.read_text().replace("%description", f"Requires: {requires}\n%description", 1))


@pytest.mark.skipif(ARCH != "x86_64_v2", reason="the ISOs are for x86_64")
def should_list_the_packages_of_the_hosts_and_the_iso(root: Path) -> None:
    # with an extra upstream RPM, which base has without its source package
    extra = TOYS / ARCH / "toyarch-1-1.x86_64.rpm"
    (root / "xcraft.toml").write_text(
        f'{TOML}{ISO}[extra_upstream.toyarch]\nurl = "{extra.as_uri()}"\nsha256 = "{sha256_of(extra)}"\n'
    )
    code, output = xcraft("contents", "--set", "base")
    assert code == 0, output
    base = output.splitlines()
    # ours, with their final versions, and what the hosts need
    assert {"trivial-1.0-1+b1.xcpng8.99.noarch", "with-deps-1.0-1+b1.xcpng8.99.noarch"} <= set(base)
    assert any(line.startswith(("bash-", "bc-")) for line in base)
    assert "toyarch-1-1.x86_64" in base
    assert not any("-debuginfo-" in line for line in base)
    sources = xcraft("contents", "--set", "base/Source")[1].splitlines()
    assert {"trivial-1.0-1+b1.xcpng8.99.src", "with-deps-1.0-1+b1.xcpng8.99.src"} <= set(sources)
    assert not any(line.startswith("toyarch-") for line in sources)
    # but that of a package of ours, which base has rather than an extra one of the same name
    assert xcraft("build", "trivial")[0] == 0
    (built,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*/RPMS/noarch/trivial-*.rpm")
    with (root / "xcraft.toml").open("a") as config:
        config.write(f'[extra_upstream.trivial]\nurl = "{built.as_uri()}"\nsha256 = "{sha256_of(built)}"\n')
    sources = xcraft("contents", "--set", "base/Source")[1].splitlines()
    assert {"trivial-1.0-1+b1.xcpng8.99.src", "with-deps-1.0-1+b1.xcpng8.99.src"} <= set(sources)
    # and the build repository has the pinned packages, with their sources, rather than the extra ones
    pin = pinned.pins(Project.find())["which"]
    rpm = pinned.repository(Project.find(), {"which": pin}) / pinned.file_name("which", pin)
    config = (root / "xcraft.toml").read_text()
    (root / "xcraft.toml").write_text(
        f'{config}[extra_upstream.which]\nurl = "{rpm.as_uri()}"\nsha256 = "{sha256_of(rpm)}"\n'
    )
    assert f"which-{pin.evr}.{pin.arch}" in xcraft("contents", "--set", "build")[1].splitlines()
    assert f"{pin.source}-{pin.evr}.src" in xcraft("contents", "--set", "build/Source")[1].splitlines()
    (root / "xcraft.toml").write_text(config)
    # the repository of the ISO and install.img, in base
    iso, image = (set(xcraft("contents", "--set", s)[1].splitlines()) for s in ("iso", "install.img"))
    assert any(line.startswith("bc-") for line in iso)
    assert any(line.startswith("bash-") for line in image)
    assert iso | image <= set(base)
    # the build repository: what the builds need, besides base
    build = xcraft("contents", "--set", "build")[1].splitlines()
    assert any(line.startswith("rpm-build-") for line in build)
    assert not set(build) & set(base)
    # all of them, by source package, with how many each set has
    code, output = xcraft("contents")
    assert code == 0, output
    assert "trivial (source)" in output
    assert f"install.img: {len(image)} packages" in output
    # why a package is in each set
    code, output = xcraft("contents", "--why", "bash")
    assert code == 0, output
    assert "install.img: bash, in [iso] installer\n" in output
    code, output = xcraft("contents", "--why", "no-such-package")
    assert code == 2
    assert "No binary package set in this snapshot contains no-such-package" in " ".join(
        output.replace("│", "").split()
    )


@pytest.mark.usefixtures("unprepared_root")
def should_refuse_unknown_sets() -> None:
    code, output = xcraft("contents", "--set", "nothing")
    assert code == 2, output
    assert "Unknown package set: nothing" in output


@pytest.mark.usefixtures("unprepared_root")
def should_compare_with_one_snapshot_only() -> None:
    code, output = xcraft("contents", "--diff", "master", "--diff-stage", "main@incoming")
    assert code == 2, output
    assert "Choose either --diff or --diff-stage" in " ".join(output.replace("│", "").split())


def should_show_the_package_changes_since_a_revision(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    commit_base(root)
    code, output = xcraft("contents", "--diff", "master")
    assert code == 0, output
    assert output == "No package changes.\n"
    # with-deps requiring an upstream package, which the hosts get with it
    _requires(root, "with-deps", "bc")
    # as Markdown, alone on stdout, for a comment: the progress of the resolution of the change on stderr, like CI's
    monkeypatch.setenv("CI", "1")
    result = runner.invoke(app, ["contents", "--diff", "master", "--markdown"])
    assert result.exit_code == 0, result.output
    assert re.match(r"\*\*base: \d+ added, 1 updated\*\*\n", result.stdout)
    assert "- added `bc` " in result.stdout
    assert "resolving" in result.stderr
    code, output = xcraft("contents", "--diff", "master")
    assert code == 0, output
    lines = output.splitlines()
    # with what bc needs, on an empty system, which the builds had, from the build repository
    assert re.fullmatch(r"base: \d+ added, 1 updated", lines[0])
    assert re.fullmatch(r"build: \d+ removed", lines[lines.index("") + 1])
    assert "  ~ with-deps 1.0-1+b1.xcpng8.99 → 1.0-1+b2.xcpng8.99" in lines
    assert any(line.startswith("  + bc ") and line.endswith(", required by with-deps (bc)") for line in lines)
    code, output = xcraft("contents", "--diff-stage", "incoming")
    assert code == 2
    assert "<remote>@<stage>[/<snapshot>]" in output


def should_tell_a_package_changing_of_architecture_only() -> None:
    # like an upstream one, as the builds of ours get other numbers then
    old, new = (
        contents.Contents(sets={"base": {"a": contents.Entry(evr="1-1", arch=arch, source="a")}}, why={})
        for arch in ("noarch", "x86_64")
    )
    (change,) = contents.changes(old, new)["base"]
    assert change.old
    assert change.new
    assert (change.name, change.old.arch, change.new.arch) == ("a", "noarch", "x86_64")
    assert contents.changes(old, old) == {}
