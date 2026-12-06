"""Build keys: what the builds of our packages are made from, as docs/build-keys.md specifies, section by section.

Nothing else computes them: xcraft.builds.buildid numbers the builds by them, and xcraft.builds.cache caches them by
them.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from xcraft.buildenv.buildlock import load_builds, locked_packages
from xcraft.buildenv.container import BUILDENV, macro_files
from xcraft.buildenv.graph import build_deps, reachable
from xcraft.buildenv.localrepo import REPO_FILE
from xcraft.buildenv.lock import cached_lock
from xcraft.packaging import links
from xcraft.packaging.specs import hash_dir

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from xcraft.buildenv.buildlock import BuildId, Builds
    from xcraft.buildenv.lock import Lock
    from xcraft.project import Project

FORMAT = 1
"""The version of how xcraft gives the builds what their keys cover, besides the scripts of the builds, like the build
trees, see rpmbuild.prepare_tree(): changed with it, to build them all again."""
SCRIPTS = (
    "Containerfile",
    "Containerfile.root",
    "rpmbuild",
    "macros.archives",
    "archives.lua",
    "build.sh",
    "chroot.py",
    "record.py",
    "made.py",
    "rpmdeps.py",
)
"""The Containerfiles of the image and of its root, and the scripts of the builds, in xcraft/buildenv/scripts/: see The
recipe."""
RECIPE = hashlib.sha256("".join([REPO_FILE, *((BUILDENV / s).read_text() for s in SCRIPTS)]).encode()).hexdigest()
"""What makes the builds, besides the settings of the image and the packages: a change to it rebuilds them all, but see
_SAME_BUILDS."""
_SAME_BUILDS: dict[str, str] = {
    # the macros undefined by xcraft.toml, none before
    "789d616e336ba9f1107c9670be93c265201bcde3e70c59156f5e4741a0b00177": (
        "22da793efe192c632edd8408e87a6f30c58b5a98fef97c20f3bcad86892b3eae"
    ),
    # rpmbuild without gaining privileges by setpriv rather than offline.py, whose network namespace the container
    # without the network made useless
    "237cf1c277ddacde33ac98ea4bc6d5590549287df6e26c8b140491ec0c45da38": (
        "6bec4158f5303f57a1b4996c6901e214bf126dff1755fa651a643659f4221144"
    ),
    # the directories of the packages linked to their source trees as the root parses their specs, the others untouched
    "67f03f3b9b6db2b8f5a09b573efebe0f90bc1fb23a9149a59aae954b4be4edca": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
    # the mark of the packages linked to their source trees renamed, the packages not linked untouched
    "db8df4afcf8074a2e110b21a79fff0cc4d0873b10fa47dfcea6dd73f63a4b839": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
    # the message of rpmbuild in xcraft shell when the archive of a linked source tree is not made again
    "88d844b7f1ec9b86d7c2e1561fcf02ff42fd1efcbc747fccd34ac2322a33a790": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
    # the names of the modules in the comments of the scripts, the packages untouched
    "5859e61833f205a6f7555f5ee5fc454b9038c364aec9e0df01e454a36a31b8d9": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
    # the dynamic BuildRequires of included files, whose builds failed
    "3973157be103392a26f4916e3e553b72009cbb07c79f65aa9f6716da27279996": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
    # the rules of ty renamed in the comments of the scripts, the packages untouched
    "20fab22a09a21128a73bb69535de7cb692f3a73b5380623b07063357e35042fc": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
    # the dynamic BuildRequires found by rpmbuild -br for every spec, whose builds failed when rpmspec -P hid them
    "f989227cdaa06daf5aa790638582059ba28833afaa7de017ba7170f03c35e5ce": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
    # the imports of rpm without ignore comments, typed by the stubs of stubs/, the packages untouched
    "7e1da6a8c6b6baacffe72cf3a65a01f6b011b64173e6fead6fc49d55185fbc57": (
        "1da9998b4f1e8a3386c949cb6d8dae7bf85e38dc8e1c0d82c149b14904f9ff8f"
    ),
}
"""Recipes making the same packages as an earlier one, by their hash, with the earliest one: their builds keep its
keys."""


def recipe_key() -> str:
    """Return the hash of the Containerfile and the scripts of the builds: the earliest one making the same packages."""
    return _SAME_BUILDS.get(RECIPE, RECIPE)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def directory(project: Project, name: str) -> str:
    """Return the hash of the directory of the package `name`, with its source tree, if any: see The package
    directory, and xcraft.packaging.links.
    """
    return links.directory_hash(hash_dir(project.package_dirs[name], project.root), links.source_tree(project, name))


def directories(project: Project, *, source_trees: bool = True) -> dict[str, str]:
    """Return the hash of the directory of each package: see The package directory. With the source trees they are
    linked to, see directory(), unless not `source_trees`, for the build IDs, which they never change.
    """
    if source_trees:
        return {name: directory(project, name) for name in project.package_dirs}
    return {name: hash_dir(path, project.root) for name, path in project.package_dirs.items()}


def recipe(project: Project) -> str:
    """Return the hash of the recipe: see The recipe."""
    config, files = project.config, list(macro_files(project).items())
    if files == sorted(files):  # by path then, whose order is the same: the keys of before the order was covered
        files = dict(files)
    return _sha256(
        json.dumps(
            [
                FORMAT,
                recipe_key(),
                # the packages of the root, not those of the image around it: its tools do not make the builds
                sorted(config.packages),
                config.macros,
                # only when given: the keys of the projects without stay the same
                *([files] if files else []),
                config.release_suffixes,
                {name: extra.model_dump() for name, extra in config.extra_upstream.items()},
                # but where the source packages are published from, and the keys checking the signatures
                {
                    name: repo.model_dump(exclude={"source_baseurl", "fingerprints"})
                    for name, repo in config.repos.items()
                },
            ],
            sort_keys=True,
        )
    )


@dataclass(frozen=True)
class Platform:
    """What the keys cover of an architecture of the project, from its specs and the locks: see The dependencies."""

    arch: str
    deps: dict[str, frozenset[str]]
    """The packages of ours each package is built against."""
    binaries: dict[str, tuple[str, ...]]
    """The binary packages of each package."""

    @classmethod
    def of(cls, project: Project, lock: Lock, builds: Builds) -> Platform:
        """Return what the keys cover of the architecture of `project`, with `lock`, its root, and `builds`."""
        packages = locked_packages(project.parsed, builds, project.arch)
        deps = build_deps(packages, lock.root.get(project.arch, []), lock.roots.of(project.arch))
        return cls(
            project.arch,
            {name: frozenset(needed) for name, needed in deps.items()},
            {name: tuple(b.name for b in package.binaries) for name, package in packages.items()},
        )


def lock_inputs(
    on: list[Platform], lock: Lock, builds: Builds, name: str, ignored: set[str] | None = None
) -> dict[str, list[object]]:
    """Return what `lock` and `builds` have for `name` on the architectures `on` it is built for, but the versions and
    the SHA-256 of the binary packages of the upstream source packages `ignored`, those xcraft reuse ignores the updates
    of: see The lock.
    """

    def pinned(arch: str, names: list[str]) -> dict[str, list[str]]:
        pins = lock.binaries.get(arch, {})
        if missing := [n for n in names if n not in pins]:  # rather than keys of unknown packages
            msg = f"the lock has no pinned {', '.join(missing)} for {arch}: run xcraft lock"
            raise RuntimeError(msg)
        return {
            n: [p.arch, p.source] if p.source in (ignored or set()) else [p.evr, p.arch, p.sha256, p.source]
            for n in names
            for p in [pins[n]]
        }

    def generated(platform: Platform) -> dict[str, list[list[str]]]:
        deps, arch = platform.deps, platform.arch
        binaries = {b for dep in reachable(deps, deps.get(name, set())) for b in platform.binaries[dep]}
        return {b: [builds.requires.of(arch).get(b, []), builds.provides.of(arch).get(b, [])] for b in sorted(binaries)}

    return {
        platform.arch: [
            pinned(platform.arch, lock.root.get(platform.arch, [])),
            pinned(platform.arch, lock.roots.of(platform.arch).get(name, [])),
            builds.buildrequires.of(platform.arch).get(name, []),
            generated(platform),
        ]
        for platform in on
        if name in platform.binaries  # those it is built for
    }


class Inputs:
    """What the build keys of a project are computed from, read once, from one lock and one lock of the builds: nothing
    else is read after, from the project or the files, see The build key.
    """

    def __init__(
        self,
        project: Project,
        hashes: dict[str, str] | None = None,
        lock: Lock | None = None,
        builds: Builds | None = None,
    ) -> None:
        """Read them for `project`, with the `hashes` of its package directories, those of directories() unless given,
        and `lock` and `builds`, its own unless given, like those of another commit.
        """
        self.lock = (lock or cached_lock(project)).model_copy(deep=True)
        self.builds = (builds or load_builds(project)).model_copy(deep=True)
        # with the specs `project` parsed already, which the locks do not change
        self.platforms = [
            Platform.of(project if p.platform == project.platform else p, self.lock, self.builds)
            for p in project.all_platforms()
        ]
        # the packages of ours each package is built against on any of the architectures: see The dependencies
        self.deps: dict[str, frozenset[str]] = {
            name: frozenset().union(*(p.deps.get(name, frozenset()) for p in self.platforms))
            for name in sorted({name for p in self.platforms for name in p.deps})
        }
        self.recipe = recipe(project)
        self.hashes = dict(hashes or directories(project))

    def of(self, component: set[str], ids: dict[str, BuildId]) -> dict[str, list[object]]:
        """Return the inputs of the packages of `component`, by name, with the build `ids` of their dependencies: see
        The build key, and Cycles.
        """
        return {
            name: [
                self.hashes[name],
                self.recipe,
                lock_inputs(self.platforms, self.lock, self.builds, name),
                [[dep, ids[dep].build, ids[dep].key] for dep in sorted(self.deps[name] - component)],
            ]
            for name in sorted(component)
        }


def key(inputs: Mapping[str, Sequence[object]], name: str) -> str:
    """Return the build key of `name`, of the `inputs` of its component: see The build key."""
    return _sha256(f"{json.dumps(inputs, sort_keys=True)}\0{name}")


def development_key(component: dict[str, list[str]], outside: dict[str, str], name: str) -> str:
    """Return the hash of the cache key of a development build of `name`, or of one built against development builds,
    with the build key and the development suffix of each package of its `component`, by name, and the cache keys of
    the packages it is built against, out of it, `outside`, by name: see The cache key.
    """
    together = _sha256(json.dumps([[component[n] for n in sorted(component)], [outside[n] for n in sorted(outside)]]))
    return _sha256(f"{together}\0{name}")
