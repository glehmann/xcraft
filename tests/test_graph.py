"""The graph of the packages: what each build needs, and the order of the builds."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from xcraft.buildenv.graph import (
    GraphError,
    build_deps,
    build_order,
    components,
    dependents,
    reachable,
    upstream_deps,
    waited_deps,
)
from xcraft.buildenv.upstream import UpstreamRequires
from xcraft.packages import Binary, Package

if TYPE_CHECKING:
    from collections.abc import Sequence


def package(name: str, buildrequires: Sequence[str] = (), **binaries: list[str]) -> Package:
    """Return a package whose binaries, given as name=requires, provide their name."""
    return Package(
        name=name,
        buildrequires=list(buildrequires),
        binaries=[
            Binary(name=binary.replace("_", "-"), evr="1-1", arch="x86_64", provides=[], requires=requires)
            for binary, requires in binaries.items()
        ],
    )


def packages(*pkgs: Package) -> dict[str, Package]:
    return {p.name: p for p in pkgs}


def should_follow_runtime_requires_of_required_binaries_only() -> None:
    # like qemu and xen: xen-libs-devel is needed, not xen-dom0-tools which requires qemu
    pkgs = packages(
        package("xen", xen_libs=[], xen_libs_devel=["xen-libs", "libc.so.6"], xen_dom0_tools=["qemu"]),
        package("qemu", ["xen-libs-devel", "gcc"], qemu=["xen-libs"]),
    )
    assert build_deps(pkgs) == {"xen": set(), "qemu": {"xen"}}


def should_include_runtime_requires_from_other_packages() -> None:
    pkgs = packages(
        package("libfoo", libfoo=[]),
        package("bar", bar_devel=["libfoo"]),
        package("app", ["bar-devel"], app=[]),
    )
    assert build_deps(pkgs)["app"] == {"bar", "libfoo"}


def should_include_what_rich_dependencies_name() -> None:
    pkgs = packages(
        package("libfoo", libfoo=[]),
        package("bar", bar_devel=["(libfoo if systemd)"]),
        package("app", ["(nothing or (bar-devel >= 1.0 with bar-devel < 2))"], app=[]),
    )
    assert build_deps(pkgs)["app"] == {"bar", "libfoo"}
    # but those needing the package, built with another alternative
    pkgs = packages(
        package("app", ["(helper or bash)", "(tool or helper)"], app=[]),
        package("helper", ["app"], helper=[]),
        package("tool", ["(app or bash)"], tool=[]),
    )
    assert build_deps(pkgs) == {"app": {"tool"}, "helper": {"app"}, "tool": set()}


def should_add_what_the_installed_binaries_wait_for() -> None:
    # trivial misses what xtool alone provides: needed by the builds installing it, by a rich dependency too, but its
    # own, or those xtool needs, which would make a cycle; and not what several provide, which it is not up to the plan
    # to choose
    pkgs = packages(
        package("xtool", ["app"], xtool=[]),
        package("trivial", trivial=[]),
        package("with-deps", ["(trivial or absent)"], with_deps=[]),
        package("app", ["trivial"], app=[]),
        package("ytool", ytool=[]),
        package("other", ytool=[]),
    )
    deps = waited_deps(build_deps(pkgs), pkgs, {"trivial": ["xtool", "ytool"]})
    assert deps == build_deps(pkgs) | {"with-deps": {"trivial", "xtool"}}


def should_include_ours_replacing_the_image_ones() -> None:
    pkgs = packages(
        package("kernel", ["bc"], kernel_headers=[]),
        package("bc", bc=[]),
        package("app", app=[]),
    )
    # bc is built with the image's kernel-headers, since kernel needs it
    assert build_deps(pkgs, ["kernel-headers", "gcc"]) == {"kernel": {"bc"}, "bc": set(), "app": {"kernel"}}


def should_include_ours_obsoleting_the_image_ones() -> None:
    release = package("release", release=[])
    release.binaries[0].obsoletes = ["almalinux-release", "centos-release < 8"]
    pkgs = packages(release, package("app", app=[]), package("tool", ["bc"], tool=[]), package("bc", bc=[]))
    # all built against release, which replaces almalinux-release, like ours of its name
    expected = {"release": set(), "app": {"release"}, "tool": {"bc", "release"}, "bc": {"release"}}
    assert build_deps(pkgs, ["almalinux-release"]) == expected
    # and in the build roots, for those having it
    assert build_deps(pkgs, [], {"tool": ["almalinux-release"]})["tool"] == {"bc", "release"}


def should_order_the_builds_after_their_dependencies() -> None:
    deps = {"a": set(), "b": {"a"}, "c": {"b"}, "d": set()}
    assert build_order(deps, ["c"]) == ["a", "b", "c"]
    assert build_order(deps, ["c"], with_deps=False) == ["c"]


def should_find_the_packages_built_against_others() -> None:
    # directly or not
    assert dependents({"a": set(), "b": {"a"}, "c": {"b"}, "d": set()}, ["a"]) == {"b", "c"}


def should_report_dependency_cycles() -> None:
    with pytest.raises(GraphError, match="dependency cycle: "):
        build_order({"a": {"b"}, "b": {"a"}}, ["a"])


def should_find_the_upstream_dependencies_of_build_roots() -> None:
    pkgs = packages(
        package("lib", ["gcc"], lib=["glibc"], lib_tools=["python3"]),
        package("app", ["lib", "python3-devel"], app=[]),
    )
    upstream = UpstreamRequires(
        requires={"gcc": ["glibc"], "glibc": [], "python3": ["glibc"], "python3-devel": ["python3"]},
        providers={"gcc": ["gcc"], "glibc": ["glibc"], "python3": ["python3"], "python3-devel": ["python3-devel"]},
    )
    deps = upstream_deps(pkgs, upstream)
    # app installs lib, which requires glibc, not lib-tools
    assert (deps["lib"], deps["app"]) == ({"gcc"}, {"glibc", "python3-devel"})
    assert reachable(deps, ["app"]) == {"app", "glibc", "python3-devel", "python3"}


def should_group_the_packages_by_cycles_in_build_order() -> None:
    deps = {"app": {"a"}, "a": {"b"}, "b": {"a", "lib"}, "lib": set(), "alone": set()}
    # each after its dependencies
    assert components(deps) == [{"lib"}, {"a", "b"}, {"alone"}, {"app"}]
