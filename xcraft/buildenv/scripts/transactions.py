"""What dnf would install, on the candidates, see candidates.py: nothing is installed, dnf only resolves the
transactions, on an empty system, or on the root of the image, installed, see load_root().
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import dnf

if TYPE_CHECKING:
    from collections.abc import Sequence

    from candidates import Candidates
    from dnf.package import Package


def _require(candidates: Candidates, dep: str) -> None:
    """Add a requirement to the goal, like dnf builddep: by provides, or else by file."""
    sack = candidates.base.sack
    selector = dnf.selector.Selector(sack)
    selector.set(provides=dep)
    if not selector.matches() and dep.startswith("/"):
        selector = dnf.selector.Selector(sack)
        selector.set(file=dep)
    if not selector.matches() and not dep.startswith("("):
        msg = f"nothing provides {dep}: when a package of ours does, build it first"
        raise dnf.exceptions.Error(msg)
    candidates.base._goal.install(select=selector)  # noqa: SLF001, like dnf builddep


def installed(
    candidates: Candidates, packages: list[Package], deps: list[str], *, weak: bool, on: Sequence[Package] = ()
) -> list[Package]:
    """Return the packages dnf installs on an empty system for `packages`, and the requirements `deps`, with the
    packages `on`, which those replacing them, by obsoleting them, can leave out, like xcp-ng-release
    almalinux-release.
    """
    base = candidates.base
    base.reset(goal=True)
    base.conf.install_weak_deps = weak
    # There is no system repository: these packages are available, never already installed.
    for items, optional in ((on, True), (packages, False)):
        for p in items:
            selector = dnf.selector.Selector(base.sack)
            selector.set(pkg=[p])
            base._goal.install(select=selector, optional=optional)  # noqa: SLF001, like dnf package_install
    for dep in deps:
        _require(candidates, dep)
    base.resolve()
    return list(base.transaction.install_set)


def load_root(candidates: Candidates, root: list[Package]) -> None:
    """Load the rpmdb of the root of the image, in /rpmdb/, as the installed packages, for installed_on_root(): the
    transactions resolved after see them installed. Exit when it does not have the packages of the `root`, resolved.
    """
    base = candidates.base
    rpmdb = Path(base.conf.installroot) / "usr/lib/sysimage/rpm"
    rpmdb.mkdir(parents=True)
    shutil.copy("/rpmdb/rpmdb.sqlite", rpmdb)
    base.sack.load_system_repo(build_cache=False)
    installed, resolved = {str(p) for p in base.sack.query().installed()}, {str(p) for p in root}
    if installed != resolved:
        sys.exit(f"the root of the image is not the one resolved: {', '.join(sorted(installed ^ resolved))}")


def installed_on_root(
    candidates: Candidates, packages: list[Package], deps: list[str], allowed: set[str]
) -> list[Package]:
    """Return the packages installed once dnf installs on the root, see load_root(), with only the `allowed` packages
    of ours, like build.sh: distro-sync of the `packages` of ours replacing those of the root, the others installed,
    and the requirements `deps`, like dnf builddep; those of the root it keeps too.
    """
    base = candidates.base
    others = base.sack.query().filter(reponame="xcraft-ours").filter(name__neq=list(allowed))
    base.sack.add_excludes(others)
    try:
        base.reset(goal=True)
        base.conf.install_weak_deps = True
        installed = base.sack.query().installed()
        names = {p.name for p in installed}
        for p in packages:
            if p.name in names:
                base.distro_sync(p.name)
            else:
                selector = dnf.selector.Selector(base.sack)
                selector.set(pkg=[p])
                base._goal.install(select=selector)  # noqa: SLF001, like dnf package_install
        for dep in deps:
            _require(candidates, dep)
        base.resolve()
    finally:
        base.sack.remove_excludes(others)
    removed = base.transaction.remove_set
    return [p for p in installed if p not in removed] + list(base.transaction.install_set)
