"""Assign build numbers in xcraft.builds. A package's key covers its dependencies' build IDs across architectures,
but excludes its own number. See docs/builds.md, docs/embargo-design.md and docs/preview-design.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from rpm_version import evr_compare

from xcraft import branches
from xcraft.buildenv.buildlock import BuildId, Reused, builds_path, load_builds, parse_builds, save_builds
from xcraft.buildenv.graph import components
from xcraft.buildenv.lock import LockedError, load_lock, lock_path, parse_lock
from xcraft.builds import buildkey
from xcraft.display import warn

if TYPE_CHECKING:
    from collections.abc import Callable

    from xcraft.buildenv.buildlock import Builds
    from xcraft.project import Project


class BuildIdError(RuntimeError):
    """Raised when the build IDs would change, which --locked forbids, or give a number to two different builds."""


class LockedBuildIdError(BuildIdError, LockedError):
    """Raised when the build IDs would change, which --locked forbids."""


class Base(NamedTuple):
    """The build IDs the current ones are numbered against, see compute()."""

    ids: dict[str, BuildId]
    """Those of the fork point, see branches.fork_point()."""
    maintenance: bool
    """Whether they are of a maintenance branch, numbered +b<n>.<m>."""
    others: tuple[dict[str, BuildId], ...]
    """Those of the maintenance branches merged, kept for the same keys."""
    parents: tuple[dict[str, BuildId], ...]
    """Those of the parents of the fork point, the first one and those of official branches, of the official commits the
    checkout merges, and of the commit of the main branch it merged since the fork point, or last on a preview, see
    branches.merged_main()."""
    preview: str | None = None
    """The preview line of the fork point, whose builds are numbered after the main branch's, if any."""


def read(project: Project) -> dict[str, BuildId]:
    """Return the build IDs of the working tree, but those of a merge conflict, which update() gives again."""
    return load_builds(project).ids


def _builds_at(project: Project, commit: str) -> Builds:
    return parse_builds(branches.git(project, "show", f"{commit}:./{builds_path(project).name}") or "")


_commits: dict[tuple[str, str], dict[str, BuildId]] = {}


def _at(project: Project, commit: str) -> dict[str, BuildId]:
    """Return the build IDs of `commit`, read once."""
    if (str(project.root), commit) not in _commits:
        _commits[str(project.root), commit] = _builds_at(project, commit).ids
    return _commits[str(project.root), commit]


def _evr(project: Project, name: str) -> str | None:
    package = project.parsed.get(name)
    return package.binaries[0].evr.removesuffix(package.dist) if package and package.binaries else None


def _newer(evr: str | None, than: str | None) -> bool:
    """Return whether the epoch-version-release `evr` is greater than `than`, both known: its builds start at 1."""
    return bool(evr and than and evr_compare(evr, than) > 0)


def _given_again(i: BuildId, previous: BuildId | None) -> bool:
    """Return whether the build ID `i` gives the number of `previous`, of a commit before, to another build."""
    return bool(previous) and previous.key != i.key and i.order <= previous.order and not _newer(i.evr, previous.evr)


def _later(i: BuildId, than: BuildId) -> bool:
    """Return whether the build ID `i` sorts after `than`: of a greater epoch-version-release, or of a greater number of
    the same one.
    """
    return _newer(i.evr, than.evr) or (not _newer(than.evr, i.evr) and i.order > than.order)


def _next(known: BuildId | None, evr: str | None, *, maintenance: bool) -> tuple[int, int]:
    """Return the number after `known`, the build ID of the fork, for a build of `evr`: +b<n+1> on the main branch,
    +b<n>.<m+1> on a maintenance one, and 1, or 0.1, for a greater epoch-version-release.
    """
    if not known or _newer(evr, known.evr):
        return (0, 1) if maintenance else (1, 0)
    return (known.number, known.sub + 1) if maintenance else (known.number + 1, 0)


def _alike(i: BuildId, evr: str | None) -> bool:
    return not _newer(evr, i.evr) and not _newer(i.evr, evr)


def _next_preview(numbered: list[BuildId], evr: str | None, line: str) -> tuple[int, int, int]:
    """Return the number of a new build of the preview `line` of `evr`, after the build IDs `numbered`, of the fork and
    of the official commits before: the latest build of the main branch of the same epoch-version-release, or +b0 for
    one it never built, and the next counter of the line on it, from 1.
    """
    alike = [i for i in numbered if i.preview in (None, line) and _alike(i, evr)]
    number, sub = max(((i.number, i.sub) for i in alike), default=(0, 0))
    counter = max((i.counter for i in alike if i.preview and (i.number, i.sub) == (number, sub)), default=0)
    return number, sub, counter + 1


def base(project: Project) -> Base | None:
    """Return the build IDs of the official branch the current one forks from, or None out of a git repository, or
    without the main branch.
    """
    if not (fork := branches.fork_point(project)):
        return None
    parents = branches.parents(project, fork.commit)
    parents = [*parents[:1], *(c for c in parents[1:] if branches.owner(project, c)), *branches.merged(project)]
    parents += branches.merged_main(project, fork.commit, preview=bool(fork.preview))
    return Base(
        _at(project, fork.commit),
        fork.maintenance,
        tuple(_at(project, c) for c in fork.others),
        tuple(_at(project, c) for c in dict.fromkeys(parents)),
        fork.preview,
    )


def _setting(declaration: dict[str, str]) -> str:
    return " and ".join(f'{kind} = "{name}"' for kind, name in declaration.items()) or "no line"


def _check_declaration(project: Project, branch: str) -> None:
    """Check that xcraft.toml declares the line of the official `branch`, and none on the main branch, see
    branches.expected(): read from the trusted name of the branch, not from the checkout.
    """
    if (expected := branches.expected(project, branch)) is None:
        return
    if expected == {} and project.config.main_branch != branch:
        msg = (
            f"this goes to {branch}, the main branch, but its xcraft.toml names {project.config.main_branch}: keep "
            f'main_branch = "{branch}"'
        )
        raise BuildIdError(msg)
    if (declared := branches.declarations(project)) == expected:
        return
    if not expected:
        msg = (
            f"this goes to {branch}, but its xcraft.toml keeps {_setting(declared)}: remove that setting from the "
            "merge, and run xcraft build --ids again. The changes of a preview or an embargo land on "
            f"{branch} by branches of their own, or once the embargo is lifted"
        )
        raise BuildIdError(msg)
    msg = (
        f"this goes to {branch}, but its xcraft.toml declares {_setting(declared)} rather than {_setting(expected)}: "
        "the branch and its branches declare it, from xcraft branch, and a merge keeps it"
    )
    raise BuildIdError(msg)


def _check_destination(project: Project) -> str | None:
    """Check that xcraft.toml declares the line of the official branch the checkout goes to, see
    branches.destination(), and return that branch, or None when unknown.
    """
    if target := branches.destination(project):
        _check_declaration(project, target)
    return target


def _previous(project: Project) -> tuple[str, list[str]] | None:
    """Return the official branch of the current commit and the commits its build IDs are checked against, see
    _check_parents(), or None for none: for a commit going to another official branch than the one it is on, like the
    tip of a maintenance branch pushed to master, the tip of that branch, which it descends from, and its other parents;
    for a commit of an official branch, its parents.
    """
    target = _check_destination(project)
    if not (head := branches.git(project, "rev-parse", "-q", "--verify", "HEAD")):
        return None
    owner = branches.owner(project, head)
    if target and target != owner and (tip := branches.tip(project, target)):
        if branches.git(project, "merge-base", "--is-ancestor", tip, head) is not None:
            return target, [tip, *branches.parents(project, "HEAD")[1:]]
        warn(f"the checkout doesn't descend from {target}, so its build IDs can't be checked against it")
        return None
    return (owner, branches.parents(project, "HEAD")) if owner else None


def _check_lift(project: Project) -> None:
    """Check that the current commit, when it declares a maintenance branch with a parent declaring an embargo, lifts
    that embargo: its only parent is the tip tested in private, and it only changes the declaration of xcraft.toml,
    embargo to maintenance of the same name, with the same files, other settings and builds.
    """
    if not (parents := (branches.git(project, "rev-parse", "HEAD^@") or "").split()):
        return  # out of git, or without parents
    head = branches.config_at(project, "HEAD")
    lifted, tested = head.get("maintenance"), [p for p in parents if branches.config_at(project, p).get("embargo")]
    if lifted is None or not tested:
        return
    before = branches.config_at(project, tested[0])
    if (embargo := before["embargo"]) != lifted:
        msg = (
            f'this declares maintenance = "{lifted}", but its parent {tested[0][:12]} declares embargo = "{embargo}": '
            f'lifting an embargo keeps its name, maintenance = "{embargo}"'
        )
        raise BuildIdError(msg)
    changes = ["it merges other commits"] if len(parents) > 1 else []
    if (diff := branches.git(project, "diff", "--name-only", "--relative", tested[0], "HEAD")) is None:
        msg = (
            f"the changes of the lift of the embargo of {lifted} since {tested[0][:12]} can't be read: git diff failed"
        )
        raise BuildIdError(msg)
    if files := sorted(set(diff.split()) - {"xcraft.toml"}):
        changes.append(f"it changes {', '.join(files)}")
    if head != {k: v for k, v in before.items() if k != "embargo"} | {"maintenance": lifted}:
        changes.append("it changes other settings of xcraft.toml")
    if changes:
        msg = (
            f"lifting the embargo of {lifted} changes more than its declaration since {tested[0][:12]}, tested in "
            f"private: {'; '.join(changes)}. The lift is a child of the tested tip only changing embargo to maintenance"
        )
        raise BuildIdError(msg)


def _check_parents(project: Project, ids: dict[str, BuildId]) -> None:
    """On an official branch, or going to one, see _previous(), check that the packages whose build key changed since
    the parents of the current commit of official branches have greater numbers, or epoch-version-releases: one number
    is never given to two different builds, even by a merge conflict resolved by keeping one side.

    On the main branch, check that the maintenance numbers come from the maintenance branches it merges, rather than
    from a fast-forward or a squash of one. Out of a preview, check that no build ID is of a preview. Check that
    xcraft.toml declares the line of the branch, see _check_declaration().
    """
    if not (found := _previous(project)):
        return
    owner, parents = found
    if not parents:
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
    _check_declaration(project, owner)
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
    """Write the build IDs `ids`, or computed, see compute(), and return the packages changed. Fail when the project is
    frozen and they would change, reuse the numbers of previous commits, see _check_parents(), or lift an embargo with
    other changes, see _check_lift(), and when a changed package gets a lower epoch-version-release than the main
    branch's, whose numbers may have been given before.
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
        _check_lift(project)
        _check_parents(project, current)  # first: compute() numbers those it refuses again
        if changed:
            msg = f"the build IDs would change, but --locked forbids it: {', '.join(changed)}"
            raise LockedBuildIdError(msg)
    if changed:
        with project.exclusive():
            builds = load_builds(project)
            builds.ids = ids
            save_builds(project, builds)
    return changed


def directory_changed(project: Project, name: str, commit: str) -> bool:
    """Return whether the directory of the package `name` changed since `commit`, with its untracked files, ignored or
    not, and those its links point to: what specs.hash_dir() covers, but its origin.
    """
    path = project.package_dirs[name]
    links = [p.resolve() for p in path.rglob("*") if p.is_symlink()]
    paths = [p.relative_to(project.root).as_posix() for p in [path, *links]]
    origin = (path / "origin").relative_to(project.root).as_posix()
    untracked = (branches.git(project, "ls-files", "--others", "--", *paths) or "").splitlines()
    return branches.git(project, "diff", "--quiet", commit, "--", *paths) is None or any(f != origin for f in untracked)


def _upstream_changes(before: dict[str, list[object]], after: dict[str, list[object]]) -> list[str]:
    """Return the upstream binary packages pinned differently in the lock inputs `before` and `after` of a package, on
    the architectures of both.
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
    """What reuses the builds of the fork for compute(), see reuse(): those of `names`, and of the packages whose only
    changes are updates of `sources` or `ours`, putting in `refused` why it does not reuse the others.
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
        """Return whether `name` has the key of the fork with its lock: only the lock changed since, not the recipe, nor
        the build IDs of the packages it is built against.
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
    """Reuse the builds of the fork, despite changes, of `names`, but those whose directories changed, and of the
    packages whose only changes are updates of the upstream source packages `sources`, or of the packages of ours
    `ours`, and return the build IDs changed. Why the others are not reused goes in `refused`.

    The packages built against them keep their builds too, unless they changed otherwise.
    """
    return update(project, _Reuses(project, names, sources, ours, identical=False, refused=refused))


def reproduced(project: Project, name: str, hashes: dict[str, str]) -> dict[str, BuildId]:
    """Return the build IDs, not written, with the build of the fork of `name` reused, as made again the same, with the
    `hashes` of the build compared.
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
    """Return the build ID of each package, numbered against `fork`, see base(), with the `hashes` of the package
    directories, by default those of now. The inputs of the keys go in `shown`, if given.

    A package keeps the build ID of the fork while it has its key, or reuses its build. It keeps one of a maintenance
    branch merged, a parent of the fork or an official commit merged, with the same key, when no other gave it to
    another build. Of several with its key, it keeps the official one, then the latest. Otherwise, a package `reuse`
    takes reuses the build of the fork, and the others get the next number, see _next(), after the highest of the fork
    and of the official commits merged.

    The numbers the main branch gave since the fork do not count: giving one again conflicts on merge, in the lines of
    the package. A build ID of the fork giving the number of a parent to another build, which --locked refuses, see
    _check_parents(), is numbered after the highest instead, so the next commit fixes it. Without the main branch, the
    numbers are those of the working tree, 1 for new packages.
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
                and (not known or _later(i, known))
                and not any(_given_again(i, p.get(name)) for p in (fork.parents if fork else ()))
            ]
            # on a preview, the official build of the same key first, like once master has the changes of the preview;
            # the latest first, like the build of master reverting a change, which hosts may have, after the fork's
            candidates = sorted(
                [*filter(None, [known]), *reused, *merged], key=lambda i: (i.preview is not None, [-n for n in i.order])
            )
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
    """Return the packages whose build ID is neither the fork's nor of a maintenance branch it merges: those of
    development builds, none without the main branch. A reused build is the main branch's.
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
