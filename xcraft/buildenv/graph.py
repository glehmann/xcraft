"""Build dependencies between the packages of a project, and with the upstream packages."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING

from xcraft.buildenv.scripts.metadata import versioned_names
from xcraft.packages import dep_name

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from collections.abc import Set as AbstractSet

    from xcraft.buildenv.upstream import UpstreamRequires
    from xcraft.packages import Binary, Package


class GraphError(RuntimeError):
    """Raised when packages cannot be ordered for building."""


def dep_names(dep: str) -> list[str]:
    """Return the capabilities of a dependency: its own, or all those a rich one, like ``(foo >= 1.0 or bar)``, names,
    which dnf chooses from.
    """
    return versioned_names(dep) if dep.startswith("(") else [dep_name(dep)]


def _build_root_binaries(packages: dict[str, Package], *, rich: bool = True) -> dict[str, list[Binary]]:
    """Return, for each package, the binaries of the project its build installs, or may install, for those named by rich
    dependencies, unless not `rich`.

    Those provide its BuildRequires, or are required at runtime by those
    binaries, since dnf installs them too in the build root.
    """
    providers: dict[str, list[Binary]] = {}
    for package in packages.values():
        for binary in package.binaries:
            for capability in {binary.name, *map(dep_name, binary.provides)}:
                providers.setdefault(capability, []).append(binary)

    def names(dep: str) -> list[str]:
        return dep_names(dep) if rich or not dep.startswith("(") else []

    def binaries_providing(capabilities: Iterable[str]) -> list[Binary]:
        return [p for capability in capabilities for name in names(capability) for p in providers.get(name, ())]

    result = {}
    for package in packages.values():
        todo = binaries_providing(package.buildrequires)
        seen: dict[str, Binary] = {}
        while todo:
            binary = todo.pop()
            if binary.name not in seen:
                seen[binary.name] = binary
                todo.extend(binaries_providing(binary.requires))
        result[package.name] = list(seen.values())
    return result


def reachable(deps: Mapping[str, AbstractSet[str]], roots: Iterable[str]) -> set[str]:
    """Return `roots` and what they depend on, directly or not."""
    found = set(roots)
    todo = list(found)
    while todo:
        for dep in deps.get(todo.pop(), set()) - found:
            found.add(dep)
            todo.append(dep)
    return found


def providers(packages: dict[str, Package]) -> dict[str, set[str]]:
    """Return the `packages` by the names and the capabilities of their binary packages."""
    found: dict[str, set[str]] = {}
    for package in packages.values():
        for binary in package.binaries:
            for capability in (binary.name, *map(dep_name, binary.provides)):
                found.setdefault(capability, set()).add(package.name)
    return found


def waited_deps(
    deps: Mapping[str, AbstractSet[str]], packages: dict[str, Package], waits: Mapping[str, Iterable[str]]
) -> dict[str, set[str]]:
    """Return `deps` with the packages the builds wait for: those alone providing the capabilities `waits` gives as
    missing for the binary packages each build installs, or may install, see _build_root_binaries(), but those that
    would make a cycle. What several provide waits for one of them, which it is not up to the plan to choose, even when
    the versions would: the capabilities are matched by name, see docs/dependencies.md.
    """
    by_capability = providers(packages)
    owners = {
        binary: {p for c in missing if len(ps := by_capability.get(c, set())) == 1 for p in ps}
        for binary, missing in waits.items()
    }
    result = {name: set(needed) for name, needed in deps.items()}
    for name, binaries in sorted(_build_root_binaries(packages).items()) if waits else ():
        for owner in sorted({o for b in binaries for o in owners.get(b.name, ())} - {name}):
            if name not in reachable(result, [owner]):
                result[name].add(owner)
    return result


def _replacing(packages: dict[str, Package]) -> dict[str, set[str]]:
    """Return the `packages` replacing the upstream ones, by their names: those of their binaries, and those they
    obsolete.
    """
    found: dict[str, set[str]] = {}
    for package in packages.values():
        for binary in package.binaries:
            for name in (binary.name, *map(dep_name, binary.obsoletes)):
                found.setdefault(name, set()).add(package.name)
    return found


def build_deps(
    packages: dict[str, Package], root: Iterable[str] = (), roots: Mapping[str, Iterable[str]] | None = None
) -> dict[str, set[str]]:
    """Return, for each package, the packages that must be built before it: those of the binaries its build installs.

    Those include our binaries replacing the upstream ones of the `root` of
    the build environment, of their names, like kernel-headers, or obsoleting
    them, like xcp-ng-release almalinux-release, in all builds but those of the
    packages they need, and those replacing the upstream ones of the build root
    of a package, of `roots`, by package, like kernel-headers with gcc, but for
    the packages they need. Those named by rich dependencies too, which dnf
    chooses from, but for the packages they need, which get another alternative.
    Dependencies on anything else are left to the build environment's
    repositories. The obsoletes are matched by name: dnf decides with the
    versions, see buildroots.py.
    """
    owners = {binary.name: package.name for package in packages.values() for binary in package.binaries}
    replacing = _replacing(packages)
    deps, possible = (
        {
            name: {owners[binary.name] for binary in binaries} - {name}
            for name, binaries in _build_root_binaries(packages, rich=rich).items()
        }
        for rich in (False, True)
    )
    for name in sorted(possible):
        for owner in sorted(possible[name] - deps[name]):
            if name not in reachable(deps, [owner]):
                deps[name].add(owner)
    for owner in sorted({o for name in root for o in replacing.get(name, ())}):
        for name in deps.keys() - reachable(deps, [owner]):
            deps[name].add(owner)
    # like resolve.py: those of ours needing it, with the dependencies of the specs and the root, keep upstream ones
    needed = {
        owner: reachable(deps, [owner])
        for owner in {o for r in (roots or {}).values() for n in r for o in replacing.get(n, ())}
    }
    for name, upstream in sorted((roots or {}).items()):
        if name in deps:
            deps[name] |= {o for n in upstream for o in replacing.get(n, ()) if name not in needed[o]}
    return deps


def upstream_deps(packages: dict[str, Package], upstream: UpstreamRequires) -> dict[str, set[str]]:
    """Return the upstream binary packages each of our packages and each upstream package needs.

    Ours need those providing their BuildRequires, or required by our binaries
    their builds install. Upstream ones need those providing their Requires.
    """
    deps = {name: set(requires) for name, requires in upstream.requires.items()}
    for name, binaries in _build_root_binaries(packages).items():
        capabilities = [*packages[name].buildrequires, *(r for binary in binaries for r in binary.requires)]
        deps[name] = {provider for c in capabilities for provider in upstream.providers.get(c, ())}
    return deps


def dependents(deps: dict[str, set[str]], names: Iterable[str]) -> set[str]:
    """Return the packages built against any of `names`, directly or not."""
    found: set[str] = set()
    todo = set(names)
    while todo:
        new = {name for name, name_deps in deps.items() if name_deps & todo} - found
        found |= new
        todo = new
    return found


def build_order(deps: dict[str, set[str]], targets: Iterable[str], *, with_deps: bool = True) -> list[str]:
    """Return `targets`, with all their dependencies unless `with_deps` is false, in build order."""
    plan = reachable(deps, targets) if with_deps else set(targets)
    try:
        # sorted, for a stable order between packages that do not depend on each other
        return list(TopologicalSorter({name: sorted(deps[name] & plan) for name in sorted(plan)}).static_order())
    except CycleError as e:
        msg = f"dependency cycle: {' -> '.join(e.args[1])}"
        raise GraphError(msg) from e


def components(deps: Mapping[str, AbstractSet[str]]) -> list[set[str]]:
    """Return the sets of packages depending on each other, a package alone otherwise, their dependencies first."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    result: list[set[str]] = []

    def visit(name: str) -> None:  # Tarjan's algorithm
        index[name] = low[name] = len(index)
        stack.append(name)
        for dep in sorted(deps[name]):
            if dep not in index:
                visit(dep)
                low[name] = min(low[name], low[dep])
            elif dep in stack:
                low[name] = min(low[name], index[dep])
        if low[name] == index[name]:
            component, member = set(), ""
            while member != name:
                member = stack.pop()
                component.add(member)
            result.append(component)

    for name in sorted(deps):
        if name not in index:
            visit(name)
    return result
