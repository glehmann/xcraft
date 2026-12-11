"""Build IDs: the numbers of the builds of our packages, with the build keys they are built from.

A package's build ID is in the lock of the builds, see xcraft.buildenv.buildlock: its number and build key. The build
key is the same on all the architectures: it covers what goes into the package on any of them, from the package
directory, the recipe and the locks, and the build IDs of the packages of ours it is built against, but not its own
number, which it decides.
A package keeps the build ID of the main branch, where the current branch forks from it, as long as its key is the
same, and gets the next number otherwise. On a maintenance branch, or a branch of one, the next number is a
maintenance one, +b<n>.<m>, after the release's +b<n>, see docs/embargo-design.md. On a preview, or a branch of one,
it is the next of the line, +b<n>.0.<name>.<c>, after the main branch's build, see docs/preview-design.md. Which
branches these are, and where the current one forks from them, is xcraft.branches'.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from rpm_version import evr_compare

from xcraft import branches
from xcraft.buildenv.buildlock import BuildId, Reused, builds_path, load_builds, parse_builds, save_builds
from xcraft.buildenv.graph import components
from xcraft.buildenv.lock import load_lock, lock_path, parse_lock
from xcraft.builds import buildkey
from xcraft.display import warn

if TYPE_CHECKING:
    from collections.abc import Callable

    from xcraft.buildenv.buildlock import Builds
    from xcraft.project import Project


class BuildIdError(RuntimeError):
    """Raised when the build IDs would change, which --locked forbids, or give a number to two different builds."""


class Base(NamedTuple):
    """The build IDs the current ones are numbered against, see compute()."""

    ids: dict[str, BuildId]
    """Those of the fork point, see branches.fork_point()."""
    maintenance: bool
    """Whether they are of a maintenance branch, numbered +b<n>.<m>."""
    others: tuple[dict[str, BuildId], ...]
    """Those of the maintenance branches merged, kept for the same keys."""
    parents: tuple[dict[str, BuildId], ...]
    """Those of the parents of the fork point, the first one and those of official branches, and of the official
    commits the checkout merges, see compute()."""
    preview: str | None = None
    """The name of the preview line of the fork point, whose builds are numbered after the main branch's, see
    _next_preview(); None out of a preview."""


def read(project: Project) -> dict[str, BuildId]:
    """Return the build IDs of the working tree, but those of a merge conflict, which update() gives again."""
    return load_builds(project).ids


def _builds_at(project: Project, commit: str) -> Builds:
    return parse_builds(branches.git(project, "show", f"{commit}:./{builds_path(project).name}") or "")


_commits: dict[tuple[str, str], dict[str, BuildId]] = {}


def _at(project: Project, commit: str) -> dict[str, BuildId]:
    """Return the build IDs of `commit`, a commit id, read once."""
    if (str(project.root), commit) not in _commits:
        _commits[str(project.root), commit] = _builds_at(project, commit).ids
    return _commits[str(project.root), commit]


def _evr(project: Project, name: str) -> str | None:
    """Return the epoch-version-release of the package `name`, without %dist, if its spec is parsed."""
    package = project.parsed.get(name)
    return package.binaries[0].evr.removesuffix(package.dist) if package and package.binaries else None


def _newer(evr: str | None, than: str | None) -> bool:
    """Return whether the epoch-version-release `evr` is greater than `than`, both known: its builds start at 1."""
    return bool(evr and than and evr_compare(evr, than) > 0)


def _given_again(i: BuildId, previous: BuildId | None) -> bool:
    """Return whether the build ID `i` gives the number of `previous`, of a commit before, to another build."""
    return bool(previous) and previous.key != i.key and i.order <= previous.order and not _newer(i.evr, previous.evr)


def _next(known: BuildId | None, evr: str | None, *, maintenance: bool) -> tuple[int, int]:
    """Return the number after `known`, the build ID of the fork, for a build of the epoch-version-release `evr`:
    +b<n+1> on the main branch, +b<n>.<m+1> on a maintenance one, and 1, or 0.1, for a greater epoch-version-release.
    """
    if not known or _newer(evr, known.evr):
        return (0, 1) if maintenance else (1, 0)
    return (known.number, known.sub + 1) if maintenance else (known.number + 1, 0)


def _alike(i: BuildId, evr: str | None) -> bool:
    """Return whether the build ID `i` is of the epoch-version-release `evr`, or tells none."""
    return not _newer(evr, i.evr) and not _newer(i.evr, evr)


def _next_preview(numbered: list[BuildId], evr: str | None, line: str) -> tuple[int, int, int]:
    """Return the number of a new build of the preview `line`, of the epoch-version-release `evr`, after the build IDs
    `numbered`, of the fork and of the official commits before: the latest build of the main branch, of the same
    epoch-version-release, +b<n>, or +b<n>.<m>, or +b0 for one it never built, like a release bumped on the preview,
    and the next counter of the line on it, from 1.
    """
    alike = [i for i in numbered if i.preview in (None, line) and _alike(i, evr)]
    number, sub = max(((i.number, i.sub) for i in alike), default=(0, 0))
    counter = max((i.counter for i in alike if i.preview and (i.number, i.sub) == (number, sub)), default=0)
    return number, sub, counter + 1


def base(project: Project) -> Base | None:
    """Return the build IDs of the official branch where the current one forks from it, see branches.fork_point(), or
    None out of a git repository, or without the main branch.
    """
    if not (fork := branches.fork_point(project)):
        return None
    parents = (branches.git(project, "rev-parse", f"{fork.commit}^@") or "").split()
    parents = [*parents[:1], *(c for c in parents[1:] if branches.owner(project, c)), *branches.merged(project)]
    return Base(
        _at(project, fork.commit),
        fork.maintenance,
        tuple(_at(project, c) for c in fork.others),
        tuple(_at(project, c) for c in parents),
        fork.preview,
    )


def _check_parents(project: Project, ids: dict[str, BuildId]) -> None:
    """On an official branch, check that the packages whose build key changed since the first parent of the current
    commit, or since its parents of official branches, like the release of another maintenance branch, have greater
    numbers, or greater epoch-version-releases: one number is never given to two different builds of an EVR, even by a
    merge conflict resolved by keeping one side. On the main branch, check that the maintenance
    numbers come from the maintenance branches it merges, the other parents, with the same keys, rather than from a
    fast-forward or a squash of one: the maintenance branches, or their release tags, must be fetched. Out of a preview,
    check that no build ID is of a preview, which a merge of one would bring.
    """
    head = branches.git(project, "rev-parse", "-q", "--verify", "HEAD")
    if not head or not (owner := branches.owner(project, head)):
        return
    if not (parents := (branches.git(project, "rev-parse", "HEAD^@") or "").split()):
        warn("the previous commit isn't fetched, so the build IDs can't be checked against it")
        return
    main = project.config.main_branch
    previous = _at(project, parents[0])
    merged = [_at(project, p) for p in parents[1:] if branches.owner(project, p)]
    if reused := sorted(
        name for name, i in ids.items() if any(_given_again(i, p.get(name)) for p in (previous, *merged))
    ):
        msg = (
            f"the build numbers of {', '.join(reused)} are given again to other builds since the previous commits: "
            "xcraft build --ids numbers them again, to commit"
        )
        raise BuildIdError(msg)
    if owner not in branches.previews(project) and (previewed := sorted(n for n, i in ids.items() if i.preview)):
        msg = (
            f"the build IDs of {', '.join(previewed)} on {owner} are of a preview, whose builds are above "
            f"{owner}'s: its changes land on {owner} by branches of their own, rather than by a merge of the preview"
        )
        raise BuildIdError(msg)
    if owner == main and (
        unmerged := sorted(
            name
            for name, i in ids.items()
            if i.sub and not i.same(previous.get(name)) and not any(i.same(m.get(name)) for m in merged)
        )
    ):
        msg = (
            f"the maintenance build numbers of {', '.join(unmerged)} on {owner} don't come from the maintenance "
            "branches it merges: merge them with a merge commit, rather than a fast-forward or a squash, and fetch them"
        )
        raise BuildIdError(msg)


def update(
    project: Project,
    reuse: Callable[[str, dict[str, BuildId]], Reused | None] | None = None,
    hashes: dict[str, str] | None = None,
    ids: dict[str, BuildId] | None = None,
) -> list[str]:
    """Write the build IDs of the packages, `ids`, or computed, and return those changed, those `reuse` takes reusing
    their builds, see compute(), with the `hashes` of the package directories, without their source trees, those of now
    by default. When the project is frozen, fail instead if they would change, or, on an official branch, if they reuse
    the numbers of the previous commits for other builds, see _check_parents(). Fail when a package changed gets a
    lower epoch-version-release than the main branch's, whose numbers may have been given before.
    """
    fork, current = base(project), read(project)
    if ids is None:
        ids = compute(project, fork, hashes or buildkey.directories(project, source_trees=False), reuse=reuse)
    changed = sorted(name for name in ids.keys() | current.keys() if ids.get(name) != current.get(name))
    forked = fork.ids if fork else {}
    if lowered := sorted(n for n in changed if n in ids and (f := forked.get(n)) and _newer(f.evr, ids[n].evr)):
        evrs = ", ".join(f"{n} {forked[n].evr} to {ids[n].evr}" for n in lowered)
        msg = (
            f"the epoch-version-release of packages goes down from that of {project.config.main_branch}: {evrs}, so "
            "their builds could get the numbers of earlier ones, and the hosts wouldn't upgrade to them: raise the "
            "epoch, or the release"
        )
        raise BuildIdError(msg)
    if project.frozen:
        _check_parents(project, current)  # first: compute() numbers those it refuses again
        if changed:
            msg = f"the build IDs would change, but --locked forbids it: {', '.join(changed)}"
            raise BuildIdError(msg)
    if changed:
        with project.exclusive():
            builds = load_builds(project)
            builds.ids = ids
            save_builds(project, builds)
    return changed


def directory_changed(project: Project, name: str, commit: str) -> bool:
    """Return whether the directory of the package `name` changed since `commit`, its untracked files included, ignored
    or not, with those its links point to, like those of another package: what its hash covers, see specs.hash_dir(),
    but its origin.
    """
    path = project.package_dirs[name]
    links = [p.resolve() for p in path.rglob("*") if p.is_symlink()]
    paths = [p.relative_to(project.root).as_posix() for p in [path, *links]]
    origin = (path / "origin").relative_to(project.root).as_posix()
    untracked = (branches.git(project, "ls-files", "--others", "--", *paths) or "").splitlines()
    return branches.git(project, "diff", "--quiet", commit, "--", *paths) is None or any(f != origin for f in untracked)


def _upstream_changes(before: dict[str, list[object]], after: dict[str, list[object]]) -> list[str]:
    """Return the upstream binary packages pinned differently in the lock inputs `before` and `after` of a package, see
    buildkey.lock_inputs(), on the architectures of both.
    """
    pins = [
        (b, a) for arch in before.keys() & after.keys() for b, a in zip(before[arch][:2], after[arch][:2], strict=True)
    ]
    return sorted(
        {
            n
            for b, a in pins
            if isinstance(b, dict) and isinstance(a, dict)
            for n in b.keys() | a.keys()
            if b.get(n) != a.get(n)
        }
    )


class _Reuses:
    """What reuses the builds of the main branch where the current one forks from it, for compute(), see reuse(): those
    of the packages `names`, and of those whose only changes are the updates of `sources` or `ours`, putting in
    `refused` why it does not reuse the others of these.
    """

    def __init__(
        self,
        project: Project,
        names: list[str],
        sources: list[str],
        ours: list[str] | None,
        *,
        identical: bool,
        refused: dict[str, str] | None = None,
    ) -> None:
        if not (found := branches.fork_point(project)):
            msg = f"reusing builds needs the main branch, {project.config.main_branch}, in a git repository"
            raise BuildIdError(msg)
        self.project, self.names, self.identical, self.refused = project, names, identical, refused
        self.fork = found.commit
        self.forked, self.forked_builds = _at(project, self.fork), _builds_at(project, self.fork)
        self.forked_lock = parse_lock(branches.git(project, "show", f"{self.fork}:./{lock_path(project).name}") or "")
        self.lock, self.builds = load_lock(project), load_builds(project)
        self.updated, self.dependencies = set(sources), set(ours or [])
        # the inputs of the keys with the locks of the fork, the rest as it is now
        self.forked_inputs = buildkey.Inputs(project, lock=self.forked_lock, builds=self.forked_builds)
        self.current = buildkey.Inputs(project)
        self.component_of = {n: component for component in components(self.forked_inputs.deps) for n in component}

    def built_alike(self, name: str) -> bool:
        """Return whether `name` has the key of the fork with its lock: only the lock changed since, not the recipe,
        nor the build IDs of the packages it is built against.
        """
        component, forked, deps = self.component_of[name], self.forked, self.forked_inputs.deps
        if name not in forked or any(d not in forked for n in component for d in deps[n] - component):
            return False
        return forked[name].matches(buildkey.key(self.forked_inputs.of(component, forked), name))  # or reuses its build

    def refusal(self, name: str, ids: dict[str, BuildId]) -> str | None:
        """Return why `name` cannot reuse its build for the updates of `sources` and `ours` only, or None."""
        if not self.built_alike(name):
            return f"it changed otherwise since {self.project.config.main_branch}"
        # the packages it is built against now only, or no longer, on an architecture, but those it ignores the changes
        # of
        platforms = zip(self.forked_inputs.platforms, self.current.platforms, strict=True)
        changed = set().union(*(f.deps.get(name, frozenset()) ^ c.deps.get(name, frozenset()) for f, c in platforms))
        if others := sorted(changed - self.dependencies):
            return f"the packages it is built against changed: {', '.join(others)}"
        # those it is built against reuse their builds too, or are those it ignores the changes of
        if rebuilt := sorted(
            d
            for d in self.forked_inputs.deps[name] - self.dependencies
            if d in ids and d in self.forked and not ids[d].same(self.forked[d])
        ):
            return f"it is built against {', '.join(rebuilt)}, not reused either"
        before = buildkey.lock_inputs(
            self.forked_inputs.platforms, self.forked_lock, self.forked_builds, name, self.updated
        )
        after = buildkey.lock_inputs(self.current.platforms, self.lock, self.builds, name, self.updated)
        if before == after:
            return None
        changes = _upstream_changes(before, after)
        return f"its build environment changed{': ' + ', '.join(changes) if changes else ''}"

    def __call__(self, name: str, ids: dict[str, BuildId]) -> Reused | None:
        if directory_changed(self.project, name, self.fork):
            return None
        if name in self.names:
            return "identical" if self.identical else "manual"
        if not (self.updated or self.dependencies):
            return None
        if (reason := self.refusal(name, ids)) and self.refused is not None:
            self.refused[name] = reason
        return None if reason else "manual"


def reuse(
    project: Project,
    names: list[str],
    sources: list[str],
    ours: list[str] | None = None,
    refused: dict[str, str] | None = None,
) -> list[str]:
    """Reuse the builds of the main branch where the current one forks from it, despite changes, of the packages
    `names`, but those whose directories changed, and of those whose only changes are updates of the upstream source
    packages `sources`, or of the packages of ours `ours` they are built against, as chosen, see BuildId.reused, and
    return those changed. Why the others are not reused goes in `refused`, by package.

    The packages built against them keep their builds too, unless they changed otherwise.
    """
    return update(project, _Reuses(project, names, sources, ours, identical=False, refused=refused))


def reproduced(project: Project, name: str, hashes: dict[str, str]) -> dict[str, BuildId]:
    """Return the build IDs, not written, with the build of the main branch of `name` reused, as made again the same,
    see reuse(), with the `hashes` of the package directories, without their source trees: those of the build
    compared.
    """
    return compute(project, base(project), hashes, reuse=_Reuses(project, [name], [], None, identical=True))


def compute(
    project: Project,
    fork: Base | None,
    hashes: dict[str, str] | None = None,
    reuse: Callable[[str, dict[str, BuildId]], Reused | None] | None = None,
    shown: dict[str, dict[str, list[object]]] | None = None,
    inputs: buildkey.Inputs | None = None,
) -> dict[str, BuildId]:
    """Return the build ID of each package, from those of the main branch where the current one forks from it, `fork`,
    see base(), from the `inputs` of the keys, read with the `hashes` of the package directories unless given (see
    xcraft.builds.buildkey.Inputs).

    The build keys are those of xcraft.builds.buildkey, see docs/build-keys.md: their inputs are put in `shown`, by
    package, if given.

    A package with the key of the fork keeps its build ID, and so does one reusing a build for the key, there or in the
    working tree, while it is the fork's, or one with the key of a maintenance branch merged, or of a parent of the fork
    or an official commit merged, which none of the others gave to another build, and a greater number than the fork's.
    Otherwise, a package `reuse` takes, with the build IDs of those before it, reuses the build of the fork, accepting
    the key; and the others get the next number of the fork's, see _next(), or of the highest of its parents and of the
    official commits merged without one of the fork, of its epoch-version-release if they have one, or 1, or 0.1, for a
    greater epoch-version-release than theirs, which tells its builds apart already: a lower one, whose numbers may have
    been given before, fails update(). The numbers the main branch gave since the fork do not count: giving one again
    conflicts on merge, in the lines of the package. A build ID of the fork giving the number of one of its parents, or
    of an official commit the checkout merges, to another build, which --locked refuses there, see _check_parents(), is
    the highest of theirs instead: the next commit numbers it again.
    Without the main branch, the numbers are those of the working tree, 1 for new packages: there is nothing to number
    them against.
    """
    inputs, current = inputs or buildkey.Inputs(project, hashes), read(project)
    ids: dict[str, BuildId] = {}
    for component in components(inputs.deps):  # the dependencies first
        of = inputs.of(component, ids)
        for name in sorted(component):
            key = buildkey.key(of, name)
            if shown is not None:
                shown[name] = of
            known = (current if fork is None else fork.ids).get(name)
            # its number given again to another build by the fork point, which --locked refuses there, or by a commit
            # merged: numbered after theirs
            if fork and known and (taken := [i for p in fork.parents if (i := p.get(name)) and _given_again(known, i)]):
                known = max(taken, key=lambda i: i.order)
            # still the fork's build
            reused = [
                i for i in (current.get(name),) if i and i.accepts and (fork is None or i.same(fork.ids.get(name)))
            ]
            # not one another official parent gave to another build, which --locked refuses, nor of another preview
            merged = [
                i
                for o in ((*fork.others, *fork.parents) if fork else ())
                if (i := o.get(name))
                and i.preview in (None, fork and fork.preview)
                and (not known or i.order > known.order)
                and not any(_given_again(i, p.get(name)) for p in (fork.parents if fork else ()))
            ]
            # on a preview, the official build of the same key first, like once master has the changes of the preview
            candidates = sorted([*filter(None, [known]), *reused, *merged], key=lambda i: i.preview is not None)
            if found := next((i for i in candidates if i.matches(key)), None):
                # with its epoch-version-release, if given before it was recorded: that of its spec, of the same key
                ids[name] = found if found.evr else found.model_copy(update={"evr": _evr(project, name)})
            elif known and reuse and (reused := reuse(name, ids)):
                ids[name] = known.model_copy(update={"accepts": key, "reused": reused})
            elif fork is None:
                number, sub = (known.number, known.sub) if known else (1, 0)
                ids[name] = BuildId(number=number, sub=sub, key=key, evr=_evr(project, name))
            else:
                evr = _evr(project, name)
                # without a build ID of the fork, after those of the official commits merged, like one adding it: of
                # its epoch-version-release, whose numbers they may have given, if they have one
                parents = [i for p in fork.parents if (i := p.get(name))]
                if fork.preview:
                    number, sub, counter = _next_preview([*filter(None, [known]), *parents], evr, fork.preview)
                else:
                    same = [i for i in parents if _alike(i, evr)]
                    last = known or max(same or parents, key=lambda i: i.order, default=None)
                    (number, sub), counter = _next(last, evr, maintenance=fork.maintenance), 0
                ids[name] = BuildId(number=number, sub=sub, preview=fork.preview, counter=counter, key=key, evr=evr)
    return ids


def proposed(fork: Base | None, ids: dict[str, BuildId]) -> set[str]:
    """Return the packages whose build ID of `ids` is not the one of the official branch where the current one forks
    from it, `fork`, see base(), nor of a maintenance branch it merges: those of development builds, none without the
    main branch. A reused build is the main branch's.
    """
    if fork is None:
        return set()
    return {name for name, i in ids.items() if not any(i.same(o.get(name)) for o in (fork.ids, *fork.others))}


def final_only(project: Project) -> bool:
    """Return whether the builds of the checkout are all final ones, without computing their IDs: out of a git
    repository, without the main branch, or on it without changes.
    """
    return branches.fork_point(project) is None or (
        branches.official(project) and not branches.git(project, "status", "--porcelain")
    )
