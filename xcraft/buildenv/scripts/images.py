"""The build environment image, its root, and its side images, the signing and lint images, installed on it, like
their Containerfiles install them: on an empty system, without weak dependencies, and without ours.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import dnf
import transactions  # next to it, in /xcraft, like those below
from metadata import OURS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from candidates import Candidates
    from dnf.package import Package
    from pinning import Pinning
    from request import Answer, Request


def _installed(
    candidates: Candidates, pinning: Pinning, packages: list[Package], deps: list[str], on: Sequence[Package] = ()
) -> list[Package]:
    """Return the packages installing `packages` and the requirements `deps`, on those of `on`, without weak
    dependencies and without ours, to pin, or raise when dnf cannot install them.
    """
    sack = candidates.base.sack
    ours = sack.query().filter(reponame=OURS)
    sack.add_excludes(ours)
    try:
        installed = transactions.installed(candidates, packages, deps, weak=False, on=on)
    finally:
        sack.remove_excludes(ours)
    pinning.need(installed)
    pinning.choose(installed)
    return installed


def tools(
    candidates: Candidates, pinning: Pinning, image: list[Package], wanted: list[str], recorded: list[str]
) -> tuple[list[str], str]:
    """Return the upstream packages installed with the tools `wanted` on the `image`, but the image's, or why they
    cannot be, or are not those to lock rather than the `recorded` ones.
    """
    needed, binaries = set(pinning.needed), candidates.binaries
    names: list[str] = []
    error = ""
    try:
        packages, deps = [binaries[n] for n in wanted if n in binaries], [n for n in wanted if n not in binaries]
        installed = _installed(candidates, pinning, packages, deps, image)
        names = sorted({p.name for p in installed} - {p.name for p in image})
    except dnf.exceptions.Error as e:
        error = str(e)
    if changed := pinning.changed(names, recorded, image):
        pinning.needed, error = needed, changed
    return names, error


def side_images(candidates: Candidates, pinning: Pinning, image: list[Package], data: Request, result: Answer) -> None:
    """Put in the `result` the upstream packages of the side images of the `data`, installed on the `image`, but the
    image's, with why they cannot be.
    """
    if sign := data.get("sign"):
        result["sign"], result["sign_error"] = tools(candidates, pinning, image, sign, data["recorded"]["sign"])
    if lint := data.get("lint"):
        result["lint"], result["lint_error"] = tools(candidates, pinning, image, lint, data["recorded"]["lint"])


def resolved(
    candidates: Candidates, pinning: Pinning, data: Request, kind: Literal["image", "root"], result: Answer
) -> list[Package]:
    """Return the packages of the image, or of its root, as `kind` tells, and put them in the `result`, with why they
    cannot be resolved, or are not those to lock. The image has those of the base image, as its check allows pinned
    packages only; the root, installed alone in /buildroot, does not.
    """
    needed = set(pinning.needed)
    packages: list[Package] = []
    wanted = [*data["image"], *data["base"]] if kind == "image" else data["root"]
    if missing := sorted(set(wanted) - candidates.binaries.keys()):
        result["errors"][kind] = f"not in the repositories, in the locked version: {', '.join(missing)}"
    else:
        try:
            packages = _installed(candidates, pinning, [candidates.binaries[n] for n in wanted], [])
        except dnf.exceptions.Error as e:
            result["errors"][kind] = str(e)
    result[kind] = names = sorted(p.name for p in packages)
    if error := pinning.changed(names, data["recorded"][kind]):
        result["errors"][kind], pinning.needed = error, needed
    return packages
