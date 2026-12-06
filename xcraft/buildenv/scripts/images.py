"""The build environment image, its root, and its side images, the signing and lint images, installed on it, like
their Containerfiles install them: on an empty system, without weak dependencies, and without ours.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import dnf
import transactions  # next to it, in /xcraft, like those below
from metadata import OURS

if TYPE_CHECKING:
    from candidates import Candidates
    from dnf.package import Package
    from pinning import Pinning


def _installed(
    candidates: Candidates, pinning: Pinning, wanted: list[str], what: str, errors: dict[str, str]
) -> list[Package]:
    """Return the packages installing the `wanted` ones on an empty system, without weak dependencies and without
    ours, with why they cannot be in `errors`, under `what`.
    """
    sack = candidates.base.sack
    ours = sack.query().filter(reponame=OURS)
    sack.add_excludes(ours)
    try:
        if missing := sorted({n for n in wanted if n not in candidates.binaries}):
            errors[what] = f"not in the repositories, in the locked version: {', '.join(missing)}"
            return []
        installed = transactions.installed(candidates, [candidates.binaries[n] for n in wanted], [], weak=False)
        pinning.need(installed)
    except dnf.exceptions.Error as e:
        errors[what] = str(e)
        return []
    finally:
        sack.remove_excludes(ours)
    pinning.choose(installed)
    return installed


def _image(candidates: Candidates, pinning: Pinning, data: dict, errors: dict[str, str]) -> list[Package]:
    """Return the packages of the image, like the Containerfile installs them: without weak dependencies, and without
    ours, with those of the base image, as the check of the image allows pinned packages only.
    """
    return _installed(candidates, pinning, [*data["image"], *data["base"]], "image", errors)


def _root(candidates: Candidates, pinning: Pinning, data: dict, errors: dict[str, str]) -> list[Package]:
    """Return the packages of the build root of the image, like the Containerfile installs them in /buildroot: alone,
    without those of the base image, without weak dependencies, and without ours.
    """
    return _installed(candidates, pinning, data["root"], "root", errors)


def _installed_with(
    candidates: Candidates, pinning: Pinning, image: list[Package], tools: list[str]
) -> tuple[list[str], str]:
    """Return the upstream packages installed with the `tools` on the `image`, without weak dependencies, but the
    image's, or why they cannot be.
    """
    sack, binaries = candidates.base.sack, candidates.binaries
    ours = sack.query().filter(reponame=OURS)
    sack.add_excludes(ours)
    try:
        packages = [binaries[n] for n in tools if n in binaries]
        installed = transactions.installed(
            candidates, packages, [n for n in tools if n not in binaries], weak=False, on=image
        )
        pinning.need(installed)
    except dnf.exceptions.Error as e:
        return [], str(e)
    finally:
        sack.remove_excludes(ours)
    pinning.choose(installed)
    return sorted({p.name for p in installed} - {p.name for p in image}), ""


def tools(
    candidates: Candidates, pinning: Pinning, image: list[Package], data: dict, kind: str
) -> tuple[list[str], str]:
    """Return the upstream packages installed with the tools `kind` of the `data` on the `image`, or why they cannot be,
    or are not those to lock.
    """
    needed = set(pinning.needed)
    wanted = data["runtime"]["tools"] if kind == "tools" else data[kind]
    names, error = _installed_with(candidates, pinning, image, wanted)
    if changed := pinning.changed(names, data["recorded"][kind], image):
        pinning.needed = needed
        return names, changed
    return names, error


def side_images(candidates: Candidates, pinning: Pinning, image: list[Package], data: dict) -> dict:
    """Return the upstream packages of the side images of the `data`, installed on the `image`, but the image's, with
    why they cannot be.
    """
    result = {}
    for kind in ("sign", "lint"):
        if data.get(kind):
            result[kind], result[f"{kind}_error"] = tools(candidates, pinning, image, data, kind)
    return result


def resolved(candidates: Candidates, pinning: Pinning, data: dict, kind: str, result: dict) -> list[Package]:
    """Return the packages of the image, or of its root, as `kind` tells, and put them in the `result`, with why they
    cannot be resolved, or are not those to lock.
    """
    needed = set(pinning.needed)
    packages = (_image if kind == "image" else _root)(candidates, pinning, data, result["errors"])
    result[kind] = sorted(p.name for p in packages)
    if error := pinning.changed(result[kind], data["recorded"][kind]):
        result["errors"][kind], pinning.needed = error, needed
    return packages
