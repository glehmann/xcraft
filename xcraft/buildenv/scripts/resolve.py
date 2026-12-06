"""Write as JSON the build environment image and the build roots of an architecture, resolved from the lock.

Run as root, natively, with the dnf python API, for any architecture: ``resolve.py <input> <output>``, with the
repositories of the architecture in /etc/yum.repos.d/, and the rpmdb of the root of the image in /rpmdb/, for the build
roots. Nothing is installed: dnf only resolves, against the metadata of the repositories, with the upstream packages of
the locked versions of their sources only, and a repository of our binary packages, written from their specs; the build
roots on the root, installed, the last.

The input has:
- ``arch``, ``suffixes``, the release suffixes of the rebuilds for an architecture, ``sources``, the locked version of
  each upstream source package, ``pins``, the version, architecture and SHA-256 of the pinned binary packages, the only
  ones of their names, versions and architectures resolved when a repository has them, ``unchecked``, the repositories
  whose packages are not signed, ``base``, the packages of the base image, ``image``, the packages installed over them,
  ``root``, those of the build root of the image, its chroot, and ``rpms``, the paths of binary packages of ours, built,
  and of extra upstream ones;
- ``ours``, our binary packages, and ``builds``, for each package of ours, its ``buildrequires`` and the ``allowed``
  binary packages of ours, of its dependencies, to resolve its build root, on the rpmdb of the root, see
  resolution._rpmdb();
- ``record``, for built binary packages of ours, the ``requires`` and ``provides`` their specs declare, and ``wanted``,
  the capabilities our specs require, to resolve what rpm generated for them;
- ``versions``, upstream source packages to give the available versions of;
- ``runtime``, with ours, what the published repositories need: the ``extra`` upstream packages published, the
  ``installer``'s, the ``iso`` packages of the repository of the ISO, and the ``tools`` making the ISO;
- ``sign`` and ``lint``, the packages of the side images, the signing and lint images, installed on the image.

The output has the locked binary ``packages``, those of them the ``unchecked`` repositories have, ``unsigned``, the
``image``, the ``root``, the upstream ``buildroots``, on the root, and the ``ours`` binary packages of each build root,
the ``requires`` and
``provides`` of the recorded binary packages, the ``errors``, by package, ``image`` for the image, the upstream packages
of the ``runtime``, with its ``runtime_errors``, and of the ``tools``, besides the image's, with their ``tools_error``,
those of ``sign`` and ``lint`` likewise, with their ``sign_error`` and ``lint_error``, the ``unlocked`` source
packages needed, the ``versions`` of those and of the given ones, oldest first, with the ``repos`` of their binary
packages, the packages of the ``sets`` of the ISO, ``iso`` and ``install.img``, and ``why`` each package is in each
set, see why.py, and the seconds of its phases, its ``timings``, for xcraft.timings.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

# dnf, and the modules of resolve.py, next to it in /xcraft
import buildroots
import dnf
import images
import published
import transactions
import why
from candidates import Candidates
from pinning import Pinning

if TYPE_CHECKING:
    from dnf.package import Package


def _generated(
    candidates: Candidates, pinning: Pinning, root: list[Package], name: str, declared: dict, wanted: list[str]
) -> tuple[list[str], list[str]]:
    """Return the packages the generated requirements of the built package `name` resolve to, on the `root`, with its
    packages too, which the published repositories need, and its generated capabilities and files the specs require,
    the `wanted` ones, but those it `declared`.
    """
    built = candidates.built[name]
    installed = transactions.installed(candidates, [built], [], weak=False, on=root)
    pinning.need(installed)
    others = candidates.base.sack.query().filter(pkg=installed).filter(name__neq=name)
    generated = [r for r in built.requires if str(r) not in declared["requires"]]
    return (
        sorted({p.name for r in generated for p in others.filter(provides=r) or others.filter(file=str(r))}),
        # and the files, which the metadata of ours, from the specs, does not have
        sorted(
            {str(p) for p in built.provides if str(p).split(" ", 1)[0] in wanted} - set(declared["provides"])
            | set(wanted) & set(built.files)
        ),
    )


def main() -> None:
    """Resolve the input of the command line into its output."""
    timings, last = {}, time.monotonic()
    data = json.loads(Path(sys.argv[1]).read_text())

    def lap(phase: str) -> None:
        nonlocal last
        timings[phase], last = round(time.monotonic() - last, 3), time.monotonic()

    lap("reading its input")
    candidates = Candidates(data)
    pinning = Pinning(candidates, data["sources"])
    lap("loading the repositories")
    result: dict = {"buildroots": {}, "ours": {}, "errors": {}, "requires": {}, "provides": {}, "runtime_errors": {}}
    image = images.resolved(candidates, pinning, data, "image", result)
    if "image" not in result["errors"]:
        result |= images.side_images(candidates, pinning, image, data)
    lap("the image and its side images")
    root = images.resolved(candidates, pinning, data, "root", result)
    lap("the root")
    for name, declared in data["record"].items():
        try:
            result["requires"][name], result["provides"][name] = _generated(
                candidates, pinning, root, name, declared, data["wanted"]
            )
        except dnf.exceptions.Error as e:
            result["errors"][name] = str(e)
    lap("what rpm generated")
    result["why"] = {}
    if runtime := data.get("runtime"):
        needed = set(pinning.needed)
        result["runtime"], groups = published.runtime(
            candidates, pinning, runtime["extra"], runtime["installer"], runtime["iso"], result["runtime_errors"]
        )
        if error := pinning.changed(result["runtime"], data["recorded"]["runtime"]):
            result["runtime_errors"]["the published packages"], pinning.needed = error, needed
        result["sets"], result["why"] = published.sets(candidates, groups, runtime["extra"])
        if runtime["tools"]:
            result["tools"], result["tools_error"] = images.tools(candidates, pinning, image, data, "tools")
    lap("what is published")
    roots = (
        buildroots.resolved(candidates, pinning, data, root, result) if data["builds"] else {}
    )  # last: on the root installed
    lap("the build roots")
    if roots:
        result["why"] |= why.of_build_roots(candidates, data, root, roots)
    lap("why the builds need their packages")
    result |= pinning.output(data)
    lap("the packages and their versions")
    result["timings"] = timings
    Path(sys.argv[2]).write_text(json.dumps(result))


if __name__ == "__main__":
    main()
