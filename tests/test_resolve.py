"""The resolver, resolve.py, and its helpers, which run in the build environment otherwise."""

from __future__ import annotations

import gzip
import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests import TOYS, config
from xcraft.buildenv import repodata
from xcraft.buildenv.container import run_natively
from xcraft.buildenv.lock import load_lock, save_lock
from xcraft.buildenv.resolution import write_packages
from xcraft.buildenv.scripts.metadata import canonical, entry, primary, versioned_names, write_repo
from xcraft.project import Project

if TYPE_CHECKING:
    from xcraft.buildenv.scripts.request import Binary

RPM, COMMON = "{http://linux.duke.edu/metadata/rpm}", "{http://linux.duke.edu/metadata/common}"


def should_name_source_packages_without_the_rebuild_suffixes() -> None:
    assert canonical("glibc-2.39-145.el10_2.src.rpm", []) == ("glibc", "2.39-145.el10_2")
    # the rebuilds of an architecture have the versions of the others
    assert canonical("lcov-2.0-5.el10_1.alma_altarch.src.rpm", [".alma_altarch"]) == ("lcov", "2.0-5.el10_1")
    assert canonical("python3.12-3.12.9-1.el10.src.rpm", []) == ("python3.12", "3.12.9-1.el10")


@pytest.mark.parametrize(
    ("dep", "attributes"),
    [
        ("foo >= 1:2.0-3", {"name": "foo", "flags": "GE", "epoch": "1", "ver": "2.0", "rel": "3"}),
        ("libfoo.so.1()(64bit)", {"name": "libfoo.so.1()(64bit)"}),
        ("(a if b)", {"name": "(a if b)"}),
        ("q&a < 1", {"name": "q&a", "flags": "LT", "epoch": "0", "ver": "1"}),
    ],
)
def should_write_dependencies_as_repository_entries(dep: str, attributes: dict[str, str]) -> None:
    element = ET.fromstring(entry(dep).replace("rpm:", ""))  # noqa: S314, ours
    assert element.attrib == attributes


def should_write_the_repository_metadata_of_our_packages(tmp_path: Path) -> None:
    binary: Binary = {
        "name": "xen-libs", "evr": "4.17.6-1.xcpng8.99", "arch": "x86_64", "package": "xen",
        "provides": ["xen-libs = 4.17.6-1.xcpng8.99"], "requires": ["glibc", "lzo"], "recommends": [],
        "supplements": [], "conflicts": ["xen-dom0-libs"], "obsoletes": ["xen-libs-compat < 4.17"],
    }  # fmt: skip
    metadata = ET.fromstring(primary([binary]))  # noqa: S314, ours
    package = metadata[0]
    assert (metadata.get("packages"), package.findtext(f"{COMMON}name")) == ("1", "xen-libs")
    version = package.find(f"{COMMON}version")
    assert version is not None
    assert version.attrib == {"epoch": "0", "ver": "4.17.6", "rel": "1.xcpng8.99"}
    requires = package.findall(f"{COMMON}format/{RPM}requires/{RPM}entry")
    assert [e.get("name") for e in requires] == ["glibc", "lzo"]
    assert not package.findall(f"{COMMON}format/{RPM}recommends")
    # dnf leaves out what ours conflict with or obsolete
    conflicts = package.findall(f"{COMMON}format/{RPM}conflicts/{RPM}entry")
    assert [e.get("name") for e in conflicts] == ["xen-dom0-libs"]
    obsoletes = package.findall(f"{COMMON}format/{RPM}obsoletes/{RPM}entry")
    assert [(e.get("name"), e.get("flags"), e.get("ver")) for e in obsoletes] == [("xen-libs-compat", "LT", "4.17")]
    # the checksums of the repository metadata
    write_repo(tmp_path, [binary])
    compressed = (tmp_path / "repodata/primary.xml.gz").read_bytes()
    assert gzip.decompress(compressed) == primary([binary])
    assert hashlib.sha256(compressed).hexdigest() in (tmp_path / "repodata/repomd.xml").read_text()


@pytest.mark.parametrize("sourcerpm", ["../../x.src.rpm", "/home/me/x.src.rpm", ".."])
def should_take_no_path_for_a_source_package(sourcerpm: str) -> None:
    # by an upstream copy which is not signed: a file would be written there
    assert repodata.sourcerpm((f"<rpm:sourcerpm>{sourcerpm}</rpm:sourcerpm>", "", "")) == ""


@pytest.mark.parametrize(
    ("dep", "names"),
    [
        ("trivial >= 1.0-2", ["trivial"]),
        ("trivial", []),  # without a version
        # rich: all the words, the capabilities with their own parentheses
        ("((a or b) with c(x))", ["a", "or", "b", "with", "c(x)"]),
    ],
)
def should_find_the_names_dependencies_refer_to_with_versions(dep: str, names: list[str]) -> None:
    assert versioned_names(dep) == names


def should_resolve_the_build_roots_dnf_installs_on_the_root(root: Path) -> None:
    config_ = config()
    config_.repos = {"toys": config_.repos["toys"]}
    project = Project(root, config_).on_host()
    work = root / "work"
    work.mkdir()
    run_natively(
        project,
        "roots",
        ["python3", "/harness/dnf_roots.py", project.arch, "/work/roots.json"],
        volumes=[
            f"{Path(__file__).parent / 'dnf_roots.py'}:/harness/dnf_roots.py:ro",
            f"{TOYS}:/toys:ro",
            f"{work}:/work",
        ],
        show="the build roots",
    )
    found = json.loads((work / "roots.json").read_text())
    same = ("rec", "repl", "cap", "obs")
    assert {case: found[case]["resolve.py"] for case in same} == {case: found[case]["dnf"] for case in same}
    # without the weak dependency of the root's, the root's packages replaced by ours, and the provider installable
    assert found["rec"]["dnf"] == [
        "toyrec-1-1.noarch", "toyrepl-0.5-1.noarch", "toyrv-0.5-1.noarch", "toyrvweak-1-1.noarch", "toytool-1-1.noarch"
    ]  # fmt: skip
    assert "toyuser-1-1.noarch" in found["repl"]["dnf"]
    assert "toycapb-1-1.noarch" in found["cap"]["dnf"]
    # resolve.py resolves a build root in one transaction, and build.sh in several: with toyrvweak in the build's
    # repository, the distro-sync of ours installs it, which conflicts with what the build needs after, and the build
    # fails; without it, as when the lock does not pin it, as here, dnf installs the build root of resolve.py
    weak = ["toyobs-1-1.noarch", "toyrepl-0.5-1.noarch", "toyrv-0.5-1.noarch", "toyrvtool-1-1.noarch"]
    assert found["weak"]["resolve.py"] == found["weakpin"]["resolve.py"] == found["weakpin"]["dnf"] == weak
    assert "toyrvweak" in found["weak"]["dnf"]
    # toyobs replaces toyrec of the root, which it obsoletes, like dnf distro-sync toyrec, in the build needing it and
    # in the others, but where something needs toyrec
    for case in ("obs", "repl"):
        assert "toyrec-1-1.noarch" not in found[case]["dnf"]
        assert "toyobs-1-1.noarch" in found[case]["dnf"]
    assert "toyrec-1-1.noarch" in found["rec"]["dnf"]


def should_list_the_upstream_packages_in_their_locked_versions_for_the_editors(root: Path) -> None:
    project = Project.find().on_host()
    lock = load_lock(project)
    lock.sources["toyrun"] = "1-1"
    save_lock(project, lock)
    packages = root / ".xcraft/packages"
    write_packages(project, packages)
    text = packages.read_text()
    # toyrun in its locked version, without the subpackage of the next one, and toypc, not locked, with its provides
    assert "toyrun\t1-1\tAn interpreter of the tests\ttoyrun = 1-1\n" in text, text
    assert "toyrun-bin" not in text
    assert "toypc\t1-1\tA library of the tests, which ours replaces\tpkgconfig(toypc) = 1\ntoypc = 1-1\n" in text, text
    # listed again once the lock changes only
    packages.write_text("")
    write_packages(project, packages)
    assert not packages.read_text()
    lock.sources["toyrun"] = "2-1"
    save_lock(project, lock)
    write_packages(project, packages)
    assert "toyrun-bin\t2-1\tThe interpreter of toyrun\t" in packages.read_text()
