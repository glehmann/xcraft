"""Development builds: the release suffixes of the packages whose build ID is not the main branch's, and the
repositories of the builds, signed for those of development builds.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from xcraft.buildenv.container import ContainerError, run_dnf
from xcraft.buildenv.graph import components
from xcraft.buildenv.localrepo import REPO_FILE, LocalRepo, repo_id
from xcraft.buildenv.rpmsign import check_signatures
from xcraft.builds import buildid
from xcraft.builds.buildid import proposed
from xcraft.builds.buildkey import Inputs
from xcraft.builds.cache import BuildError, builds_repo, cache_keys, cached_build, release_suffix
from xcraft.display import print_log_line
from xcraft.packages import is_debug
from xcraft.project import write_atomically
from xcraft.signing import KEY_FILE, run_signer

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from xcraft.buildenv.buildlock import BuildId
    from xcraft.project import Project


_COUNTERS = TypeAdapter(dict[str, tuple[int, str, str]])
"""The counters of the development builds, by package, epoch-version-release and build number: the counter, and the
fingerprint and the identifier of the last one, in .xcraft/dev-builds.json, see _suffixes()."""


def _counters(project: Project) -> dict[str, tuple[int, str, str]]:
    path = project.state / "dev-builds.json"
    return _COUNTERS.validate_json(path.read_bytes()) if path.exists() else {}


def _current(
    project: Project, hashes: dict[str, str] | None = None
) -> tuple[Inputs, dict[str, BuildId], dict[str, str], set[str]]:
    """Return the inputs of the keys, the build IDs, the cache keys of the final builds, and the packages with
    development builds, computed once, with the `hashes` of the package directories, those of now by default.
    """
    fork, inputs = buildid.base(project), Inputs(project, hashes)
    ids = buildid.compute(project, fork, inputs=inputs)
    return inputs, ids, cache_keys(project, ids=ids, inputs=inputs), proposed(fork, ids)


def developed(project: Project) -> set[str]:
    """Return the packages whose build ID is not the main branch's: their builds are development builds."""
    fork = buildid.base(project)
    return proposed(fork, buildid.compute(project, fork))


def _suffixes(
    project: Project,
    current: tuple[Inputs, dict[str, BuildId], dict[str, str], set[str]],
    suffix: Callable[[dict[str, str], str], dict[str, str]],
) -> dict[str, str]:
    """Return the suffixes of the development builds of `current`, see _current(), by package, those `suffix` returns
    for the developed packages of each component, with the keys of their counters, and the fingerprint of the
    component: the hash of the final cache keys of its packages and of the cache keys of the packages they are built
    against, out of it, with their suffixes, chosen before, rather than with their own counters.
    """
    inputs, ids, final, developed = current
    suffixes: dict[str, str] = {}
    for component in components(inputs.deps):  # the dependencies first
        members = {name: f"{name} {ids[name].evr} {ids[name].build}" for name in sorted(component & developed)}
        if not members:
            continue
        keys = cache_keys(project, suffixes, ids=ids, inputs=inputs)
        outside = {dep: keys[dep] for name in component for dep in inputs.deps[name] - component}
        inside = [final[name] for name in sorted(component)]
        suffixes |= suffix(
            members, hashlib.sha256(json.dumps([inside, dict(sorted(outside.items()))]).encode()).hexdigest()
        )
    return suffixes


def dev_counter() -> int | None:
    """Return the counter of all the development builds, $XCRAFT_DEV_COUNTER, if any."""
    if not (counter := os.environ.get("XCRAFT_DEV_COUNTER")):
        return None
    if not counter.isdigit() or not 0 < int(counter) < 2**31:
        msg = f"$XCRAFT_DEV_COUNTER must be a positive number: {counter}"
        raise BuildError(msg)
    return int(counter)


def dev_keys(
    project: Project, ident: str | None, hashes: dict[str, str] | None = None
) -> tuple[dict[str, str], dict[str, str]]:
    """Return the cache keys of the builds, see xcraft.builds.cache.cache_keys(), with the release suffixes of the
    development builds, ``~<n>.<ident>``, and those suffixes: of the packages whose build ID is not the main branch's,
    see xcraft.builds.buildid, or none for final builds, without `ident`.

    The counter <n> of a package, epoch-version-release and build number, from 1 for a new one, goes up when the inputs
    of its build, those of the development builds it is built against included, or `ident` change, so that a development
    build upgrades the previous ones, whatever their identifiers, and a build of the same inputs is cached: the suffixes
    are those the builds have, or would have, until keep_built() keeps the counters of new ones. The developed packages
    of a component, built against each other, have the same counter, the next one when one of them changed. The `hashes`
    of the package directories are those of now by default.

    $XCRAFT_DEV_COUNTER gives the counter of all the development builds instead, like the run number of a CI
    workflow, which only grows, as CI keeps nothing between its runs.
    """
    if ident is None:
        return cache_keys(project, {}, hashes), {}
    current, counters, fixed = _current(project, hashes), _counters(project), dev_counter()

    def suffix(members: dict[str, str], fingerprint: str) -> dict[str, str]:
        if fixed is not None:
            return dict.fromkeys(members, f"~{fixed}.{ident}")
        kept = [counters.get(key, (0, "", "")) for key in members.values()]
        counter = kept[0][0]
        if any(last != (counter, fingerprint, ident) for last in kept):
            counter = max(last[0] for last in kept) + 1
        return dict.fromkeys(members, f"~{counter}.{ident}")

    suffixes = _suffixes(project, current, suffix)
    return cache_keys(project, suffixes, ids=current[1], inputs=current[0]), suffixes


def keep_built(
    project: Project, ident: str | None, autorev: dict[str, str], names: list[str], hashes: dict[str, str]
) -> None:
    """Keep the counters of the development builds of `names`, just made with the suffixes `autorev`, for the inputs
    they have once built, with the project's generated files, across `clean`: the `hashes` of the package directories
    the builds started with, which may have changed since.
    """
    if ident is None or not (built := [name for name in names if name in autorev]):
        return
    counters = _counters(project)

    def keep(members: dict[str, str], fingerprint: str) -> dict[str, str]:
        for name, key in members.items():
            if name in built:
                counters[key] = (int(autorev[name][1:].split(".")[0]), fingerprint, ident)
        return {name: autorev[name] for name in members if name in autorev}  # as built

    _suffixes(project, _current(project, hashes), keep)
    project.state.mkdir(exist_ok=True)
    write_atomically(
        project.state / "dev-builds.json", _COUNTERS.dump_json(dict(sorted(counters.items())), indent=1).decode() + "\n"
    )


def built_dev_suffixes(project: Project) -> dict[str, str]:
    """Return the release suffixes of the development builds, as last built: those whose inputs did not change since,
    whatever their identifiers.
    """
    counters = _counters(project)

    def last(members: dict[str, str], fingerprint: str) -> dict[str, str]:
        return {
            name: f"~{counter}.{ident}"
            for name, key in members.items()
            for counter, last, ident in [counters.get(key, (0, "", ""))]
            if last == fingerprint
        }

    return _suffixes(project, _current(project), last)


def make_repo(project: Project, names: list[str], dest: Path, keys: dict[str, str], *, alone: bool = False) -> None:
    """Make `dest` a repository with the builds of `names`, with their `keys`, and the extra upstream RPMs.

    Check that everything they require is available, from this repository or from the
    build environment's ones. With `alone`, the repository only has them, to install over a host's packages, and
    they are checked with our other builds.
    """
    if missing := [name for name in names if not cached_build(project, name, keys[name]).exists()]:
        msg = f"not built: {', '.join(missing)}"
        raise BuildError(msg)
    repo = LocalRepo(project, dest)
    repo.reset(extra_upstream=not alone)
    for name in names:
        repo.add(cached_build(project, name, keys[name]))
    repo.index()
    checked, check = repo, f"--check {repo_id(project)}"
    if alone:
        checked = builds_repo(project, keys)
        check += "".join(
            f" --pkg {n}"
            for name in names
            for n in project.packages[name].built_names(release_suffix(keys[name]))
            if not is_debug(n)
        )
    # without best=False, repoclosure only considers the newest version of each package, even when the
    # priority of our repository makes dnf install an older one
    checked.index()
    try:
        run_dnf(
            project,
            "repoclosure",
            f"--refresh repoclosure --setopt=best=False {check}",
            volumes=[f"{checked.path}:/xcraft-repo:ro"],
            show="checking dependencies",
            repos={"xcraft.repo": REPO_FILE.format(repo=repo_id(project))},
        )
    except ContainerError:
        for line in (project.state / "logs/_repoclosure.log").read_text().splitlines():
            if line.startswith(("package:", "  unresolved deps", "    ")):
                print_log_line(line)
        msg = "the development builds have unsatisfied dependencies, listed above"
        raise BuildError(msg) from None


DEV_KEY_FILE = "RPM-GPG-KEY-xcraft-test"
"""The developer's key, in the repositories of development builds."""


def sign_repo(project: Project, output: Path, developed: list[str], keys: dict[str, str]) -> list[str]:
    """Sign the metadata of the repository `output` of the development builds `developed`, with their `keys`, by the
    key of the command, and return the files of the public keys of the repository and of the signers of its packages,
    which keep the signatures of their builds: of the key of the command, or of a former one.
    """
    signer, signers = run_signer(project), {}
    for name in developed:
        build = cached_build(project, name, keys[name])
        rpms = [rpm.name for rpm in (build / "RPMS").rglob("*.rpm")]
        public_key = signers.setdefault(build.parents[2].name, (build / KEY_FILE).read_text())
        check_signatures(project, output, rpms, what="development packages", public_key=public_key)
    signer.sign_file(output / "repodata/repomd.xml")
    (output / DEV_KEY_FILE).write_text(signer.public_key())
    files = [DEV_KEY_FILE]
    for fingerprint, public_key in signers.items():
        if fingerprint != signer.key:
            (output / (file := f"{DEV_KEY_FILE}-{fingerprint}")).write_text(public_key)
            files.append(file)
    return files
