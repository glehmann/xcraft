"""Write as JSON the build roots of the cases of test_resolve.py, by case, as resolve.py resolves them on the rpmdb of
their root, and as dnf installs them in a copy of the root, like build.sh: the NEVRAs of each, or the error.

Run in the base image, with the toys in /toys/ and the repository toys of their architecture:
``dnf_roots.py <arch> <output>``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, "/xcraft")
import buildroots  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
import dnf  # pyright: ignore[reportMissingImports]
import images  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from candidates import Candidates  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from pinning import Pinning  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]

if TYPE_CHECKING:
    from xcraft.buildenv.scripts.request import Answer, Binary, Build, Recorded, Request

ROOT = ["toyrec", "toyrepl", "toyrv"]


def ours(name: str, evr: str, recommends: list[str], obsoletes: list[str]) -> Binary:
    """Return a binary package of ours, as xcraft writes it for resolve.py, from its spec."""
    return {
        "name": name,
        "evr": evr,
        "arch": "noarch",
        "package": name,
        "provides": [f"{name} = {evr}"],
        "requires": [],
        "recommends": recommends,
        "supplements": [],
        "conflicts": [],
        "obsoletes": obsoletes,
    }


OURS = [
    ours("toyrepl", "0.5-1", [], []),
    ours("toyrv", "0.5-1", ["toyrvweak"], []),
    ours("toyobs", "1-1", [], ["toyrec"]),
]
"""Ours: toyrepl and toyrv replace the packages of the root of their names in all the builds, which do not need them,
and toyobs replaces toyrec, which it obsoletes, in the build needing it, and in the others where it can."""
CASES = {"rec": ["toytool"], "repl": ["toyuser"], "cap": ["toycap"], "weak": ["toyrvtool"], "obs": ["toyobs"]}
UPSTREAM = ["dnf", "-y", "-q", "--releasever=10", "--disablerepo=*", "--enablerepo=toys"]
DNF = [
    *UPSTREAM, "--repofrompath=ours,file:///toys/ours", "--setopt=ours.priority=1", "--setopt=ours.gpgcheck=0",
    "--setopt=ours.metadata_expire=0",
]  # fmt: skip
"""dnf, like build.sh: with the repository of ours, of a higher priority."""


def nevras(root: str) -> list[str]:
    cmd = ["rpm", "--root", root, "-qa", "--qf", "%{NEVRA}\n"]
    return sorted(subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.split())


def installed(root: str, allowed: list[str], replace: list[str], srpm: str, unpinned: list[str]) -> list[str] | str:
    """Return the packages of the build root dnf installs in a copy of the root, like build.sh, with the `allowed`
    packages of ours only, and without the `unpinned` upstream ones, like the repositories of the build, or its error.
    """
    dnf = [*DNF, f"--installroot={root}", f"--setopt=ours.includepkgs={','.join(allowed)}"]
    dnf += [f"--setopt=toys.excludepkgs={','.join(unpinned)}"] if unpinned else []
    try:
        if replace:
            subprocess.run([*dnf, "distro-sync", *replace], check=True, capture_output=True, text=True)
        subprocess.run([*dnf, "builddep", srpm], check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        return str(e.stderr).strip()
    return nevras(root)


def resolved(data: Request) -> tuple[dict[str, list[str] | str], Answer]:
    """Return the build roots of `data` resolve.py resolves, by build, or their errors, and its answer."""
    candidates = Candidates(data)
    pinning = Pinning(candidates, data["sources"])
    result: Answer = {
        "image": [], "root": [], "buildroots": {}, "ours": {}, "obsoleted": {}, "shadows": {}, "errors": {},
        "requires": {}, "provides": {}, "runtime_errors": {}, "why": {},
    }  # fmt: skip
    root = images.resolved(candidates, pinning, data, "root", result)
    roots = buildroots.resolved(candidates, pinning, data, root, result)
    return {n: sorted(str(p) for p in roots[n]) if n in roots else result["errors"][n] for n in data["builds"]}, result


def main() -> None:
    arch, output = sys.argv[1:]
    # for dnf, like the image's root: upstream packages only, without weak dependencies
    subprocess.run([*UPSTREAM, "--installroot=/root", "--setopt=install_weak_deps=False", "install", *ROOT], check=True)
    # for resolve.py, like xcraft makes it: the headers of the RPMs of the root, without installing them
    rpms = [f"/toys/{arch}/{name}-1-1.noarch.rpm" for name in ROOT]
    subprocess.run(["rpm", "--root", "/db", "--initdb"], check=True)
    subprocess.run(
        ["rpm", "--root", "/db", "-i", "--justdb", "--noscripts", "--notriggers", "--ignorearch", *rpms], check=True
    )
    Path("/rpmdb").mkdir()
    shutil.copy("/db/usr/lib/sysimage/rpm/rpmdb.sqlite", "/rpmdb")
    builds: dict[str, Build] = {f"toybuild-{c}": {"buildrequires": deps, "allowed": []} for c, deps in CASES.items()}
    builds["toybuild-repl"]["allowed"] = ["toyrepl"]
    builds["toybuild-obs"]["allowed"] = ["toyobs"]
    recorded: Recorded = {"image": [], "root": [], "sign": [], "lint": [], "runtime": [], "tools": [], "buildroots": {}}
    data: Request = {
        "arch": arch, "suffixes": [], "sources": {}, "pins": {}, "unchecked": [], "base": [], "image": [], "root": ROOT,
        "rpms": [], "ours": OURS, "builds": builds, "record": {}, "wanted": [], "versions": [], "recorded": recorded,
        "rpmdb": "toys",
    }  # fmt: skip
    (planned, answer), found = resolved(data), {}
    # and the build of toyrvtool, with toyrvweak, which it conflicts with, not pinned: not in the build's repository
    for case, unpinned in [*((c, []) for c in CASES), ("weakpin", ["toyrvweak"])]:
        name = f"toybuild-{case.removesuffix('pin')}"
        # like rpmbuild.root_replacements(): of the names of ours, or obsoleted by them, like toyrec by toyobs
        ours = answer["ours"].get(name, [])
        replace = sorted({*ours, *answer["obsoleted"].get(name, [])} & set(ROOT))
        shutil.copytree("/root", f"/{case}", symlinks=True)
        allowed = [*ours, *builds[name]["allowed"]]
        found[case] = {
            "resolve.py": planned[name],
            "dnf": installed(f"/{case}", allowed, replace, f"/toys/builds/{name}-1-1.src.rpm", unpinned),
        }
    Path(output).write_text(json.dumps(found))


if __name__ == "__main__":
    try:
        main()
    except dnf.exceptions.Error as e:
        sys.exit(str(e))
