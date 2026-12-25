"""Build dependencies between the packages of a project, and with the upstream packages."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Literal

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
    """Return the capabilities of a dependency: its own, or all those a rich one names, which dnf chooses from."""
    return versioned_names(dep) if dep.startswith("(") else [dep_name(dep)]


def _build_root_binaries(packages: dict[str, Package], *, rich: bool = True) -> dict[str, list[Binary]]:
    """Return, for each package, the binaries of the project its build installs, or may install for those named by rich
    dependencies, unless not `rich`: those providing its BuildRequires, and those they require.
    """
    providers: dict[str, list[Binary]] = {}
    for package in packages.values():
        for binary in package.binaries:
            for capability in {binary.name, *map(dep_name, binary.provides)}:
                providers.setdefault(capability, []).append(binary)

    def binaries_providing(deps: Iterable[str]) -> list[Binary]:
        named = (name for dep in deps if rich or not dep.startswith("(") for name in dep_names(dep))
        return [binary for name in named for binary in providers.get(name, ())]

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


def providers(packages: dict[str, Package], by: Literal["provides", "obsoletes"] = "provides") -> dict[str, set[str]]:
    """Return the `packages` by the names of their binary packages and the capabilities those provide, or obsolete."""
    found: dict[str, set[str]] = {}
    for package in packages.values():
        for binary in package.binaries:
            for capability in (binary.name, *map(dep_name, getattr(binary, by))):
                found.setdefault(capability, set()).add(package.name)
    return found


def waited_deps(
    deps: Mapping[str, AbstractSet[str]], packages: dict[str, Package], waits: Mapping[str, Iterable[str]]
) -> dict[str, set[str]]:
    """Return `deps` with the packages the builds wait for. `waits` gives the capabilities each binary package misses:
    the one package providing such a capability is added to the packages installing that binary, unless it makes a
    cycle. A capability several packages provide is left out, as the plan cannot choose one. The capabilities are
    matched by name, see docs/dependencies.md.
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


def build_deps(
    packages: dict[str, Package], root: Iterable[str] = (), roots: Mapping[str, Iterable[str]] | None = None
) -> dict[str, set[str]]:
    """Return, for each package, the packages that must be built before it: those of the binaries its build installs.

    Our binaries replacing upstream ones, by their name, like kernel-headers, or by obsoleting them, like xcp-ng-release
    almalinux-release, are installed too: those replacing packages of the `root` in all the builds, and those replacing
    packages of the build root of a package, from `roots`, in its build. A package that such a replacement itself needs
    is built before it, with the upstream one. The packages that rich dependencies name are included as well, unless
    that makes a cycle: dnf then takes another alternative. The obsoletes are matched by name: dnf checks the versions.
    """
    owners = {binary.name: package.name for package in packages.values() for binary in package.binaries}
    replacing = providers(packages, "obsoletes")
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
    """Return the upstream binary packages each of our packages and each upstream package needs: those providing the
    BuildRequires of ours and the Requires of their binaries, and the Requires of the upstream ones.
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
