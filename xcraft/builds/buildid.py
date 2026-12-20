"""Assign build numbers in xcraft.builds. A package's key covers its dependencies' build IDs across architectures,
but excludes its own number. See docs/builds.md, docs/embargo-design.md and docs/preview-design.md.
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from functools import cmp_to_key
from typing import TYPE_CHECKING, NamedTuple

from rpm_version import evr_compare

from xcraft import branches
from xcraft.buildenv.buildlock import (
    BUILD,
    BuildId,
    Builds,
    Reused,
    builds_path,
    load_builds,
    parse_builds,
    save_builds,
)
from xcraft.buildenv.graph import components
from xcraft.buildenv.lock import LockedError, load_lock, lock_path, parse_lock
from xcraft.builds import buildkey
from xcraft.display import warn
from xcraft.distribution.released import ReleaseError, released_commit

if TYPE_CHECKING:
    from collections.abc import Callable

    from xcraft.project import Project


class BuildIdError(RuntimeError):
    """Raised when the build IDs would change, which --locked forbids, or give a number to two different builds."""


class LockedBuildIdError(BuildIdError, LockedError):
    """Raised when the build IDs would change, which --locked forbids."""


class Base(NamedTuple):
    """What the current build IDs are numbered against, see compute()."""

    ids: dict[str, BuildId]
    """Those of the fork point, see branches.fork_point(): the builds of the same IDs are final ones."""
    maintenance: bool
    """Whether they are of a maintenance branch, numbered +b<n>.<m>."""
    snapshots: tuple[Builds, ...]
    """The build IDs and history the builds are numbered from: first those of the accepted commit of the line, see
    branches.numbered_from(), then those of the commits of other lines it incorporates, see branches.incorporated()."""
    preview: str | None = None
    """The preview line of the fork point, whose builds are numbered after the main branch's, if any."""
    numbered: str | None = None
    """The commit of the first snapshot, since which a package whose directory changed reuses no build."""
    point: str | None = None
    """The commit of the fork point, on the first-parent line of the official branch."""


def read(project: Project) -> dict[str, BuildId]:
    """Return the build IDs of the working tree, but those of a merge conflict, which update() gives again."""
    return load_builds(project).ids


def _builds_at(project: Project, commit: str) -> Builds:
    return parse_builds(branches.file_at(project, commit, builds_path(project).name) or "")


_snapshots: dict[tuple[str, str], Builds] = {}


def _snapshot(project: Project, commit: str) -> Builds:
    """Return the lock of the builds of `commit`, read once."""
    if (str(project.root), commit) not in _snapshots:
        _snapshots[str(project.root), commit] = _builds_at(project, commit)
    return _snapshots[str(project.root), commit]


def _at(project: Project, commit: str) -> dict[str, BuildId]:
    """Return the build IDs of `commit`, read once."""
    return _snapshot(project, commit).ids


def _evr(project: Project, name: str) -> str | None:
    package = project.parsed.get(name)
    return package.binaries[0].evr.removesuffix(package.dist) if package and package.binaries else None


def _alike(evr: str, other: str) -> bool:
    """Return whether rpm compares the epoch-version-releases `evr` and `other` as equal, like 1.0-1 and 1.00-1."""
    return evr == other or evr_compare(evr, other) == 0


_ORDER = cmp_to_key(lambda a, b: evr_compare(f"0-{a}", f"0-{b}"))
"""What the build numbers, like "42.1", sort by: their order in rpm, as the suffixes of releases."""
_EVR_ORDER = cmp_to_key(evr_compare)


def _numbers(snapshots: tuple[Builds, ...], name: str, unknown: str | None) -> dict[str, str]:
    """Return the highest build number of `name` by epoch-version-release in `snapshots`, of their build IDs and
    history, those rpm compares as equal under the first one found. A build ID without its epoch-version-release, given
    before it was recorded, counts as of `unknown`, if any.
    """
    found: dict[str, str] = {}
    numbers = [(e, b) for s in snapshots for e, b in s.history.get(name, {}).items()]
    numbers += [(e, str(i.build)) for s in snapshots if (i := s.ids.get(name)) and (e := i.evr or unknown)]
    for evr, build in numbers:
        alike = next((e for e in found if _alike(e, evr)), evr)
        if alike not in found or _ORDER(build) > _ORDER(found[alike]):
            found[alike] = build
    return found


def _top(numbers: dict[str, str], evr: str) -> str | None:
    return next((b for e, b in numbers.items() if _alike(e, evr)), None)


def _next(top: str | None, fork: Base) -> BuildId:
    """Return the number after `top`, the highest of the epoch-version-release, with a placeholder key: +b<n+1> on the
    main branch, +b<n>.<m+1> on a maintenance one, +b<n>.<m>.0.<preview>.<c+1> on a preview, the counter from 1 above
    a number of the main branch; and +b1, +b0.1 or +b0.0.<preview>.1 without `top`.
    """
    number, sub, line, counter = m.groups() if top and (m := BUILD.fullmatch(top)) else ("0", None, None, "0")
    number, sub, counter = int(number), int(sub or 0), int(counter or 0)
    if fork.preview:
        counter = counter + 1 if line == fork.preview else 1
        return BuildId(number=number, sub=sub, preview=fork.preview, counter=counter, key="0" * 64)
    if fork.maintenance:
        return BuildId(number=number, sub=sub + 1, key="0" * 64)
    return BuildId(number=number + 1, key="0" * 64)


def history(snapshots: tuple[Builds, ...], ids: dict[str, BuildId]) -> dict[str, dict[str, str]]:
    """Return the history of the build numbers after the build IDs `ids`, numbered against `snapshots`: for each
    package, the removed ones too, the highest number of each epoch-version-release, but the one its build ID has.
    """
    found: dict[str, dict[str, str]] = {}
    for name in sorted({n for s in snapshots for n in (*s.ids, *s.history)} | ids.keys()):
        i = ids.get(name)
        numbers = _numbers((*snapshots, Builds(ids={name: i} if i else {})), name, i.evr if i else None)
        if i and i.evr:
            numbers = {e: b for e, b in numbers.items() if not (_alike(e, i.evr) and b == str(i.build))}
        if numbers:
            found[name] = {e: numbers[e] for e in sorted(numbers, key=_EVR_ORDER)}
    return found


def base(project: Project, previous: str | None = None) -> Base | None:
    """Return what the build IDs are numbered against, or None out of a git repository, without the main branch, or
    for a promotion, whose build IDs are those recorded, see Project.promoted:
    from `previous`, the commit before a push, if given, see branches.before_push(); from the checkout rewriting the
    official branch, see branches.displaced(), whose build IDs check_rewrite() checks; otherwise see
    branches.numbered_from().
    """
    if project.promoted or not (fork := branches.fork_point(project)):
        return None
    if previous:
        numbered = branches.before_push(project, previous)
    elif branches.displaced(project, fork):
        numbered = branches.git(project, "rev-parse", "HEAD") or fork.commit
    else:
        numbered = branches.numbered_from(project, fork)
    commits = [numbered, *branches.incorporated(project, fork, numbered)]
    commits += filter(None, [_adopted(project, fork, numbered)])
    return Base(
        _at(project, fork.commit),
        fork.maintenance,
        tuple(_snapshot(project, c) for c in commits),
        fork.preview,
        numbered,
        fork.commit,
    )


_releases: dict[tuple[str, str, str, str], str] = {}
"""The commits of the releases verified, by project, storage, release and stage: one for all the command does."""


def forget() -> None:
    """Forget the releases verified, for the next command, in the same process like the tests."""
    _releases.clear()


def _trust(config: dict[str, object]) -> str | None:
    """Return the settings of the project `config` telling which release users have, to compare: [publish.stable], the
    release, and the remote storage of the stable stage, with the keys it trusts. None without a stable stage.
    """
    publish = config.get("publish")
    publish = publish if isinstance(publish, dict) else {}
    if not isinstance(stable := publish.get("stable"), dict):
        return None
    remotes = config.get("remote")
    storage = remotes.get(stable.get("storage", "main")) if isinstance(remotes, dict) else None
    return json.dumps([stable, publish.get("release"), storage], sort_keys=True)


def _release(project: Project, numbered: str, why: str) -> str | None:
    """Return the commit of the release users have, see Publish.stable, read once for the command, and verified, see
    released_commit(), or None for a project without a stable stage, as the accepted commit `numbered` is, rather than
    the checkout, which may change it. Raise when its settings differ in the checkout, when the release can't be
    verified, or isn't fetched, telling `why` it is needed.
    """
    if not (trusted := _trust(branches.config_at(project, numbered))):
        return None
    if _trust(tomllib.loads((project.root / "xcraft.toml").read_text())) != trusted:
        msg = (
            f"{why}, but it changes [publish.stable], the release, or the remote storage of the stable stage, which "
            f"tell what the release is, from {numbered[:12]}: change them in a commit of their own"
        )
        raise BuildIdError(msg)
    if not (stable := project.config.publish.stable):  # as the trusted settings
        return None
    release = project.config.publish.release
    if (pinned := (str(project.root), stable.storage, release, stable.stage)) not in _releases:
        try:
            commit = released_commit(project, stable.storage, release, stable.stage)
        except ReleaseError as e:
            msg = f"{why}, but the release, the latest snapshot of {stable.stage}, can't be verified: {e}"
            raise BuildIdError(msg) from None
        _releases[pinned] = branches.fetched(project, commit, f"the commit of the release in {stable.stage}")
    return _releases[pinned]


def _adopted(project: Project, fork: branches.Fork, numbered: str) -> str | None:
    """Return the commit of the release users have, see _release(), when the checkout newly incorporates it, besides
    `numbered`: the main branch adopts its builds and history, and a maintenance or embargo line those of the release of
    another fix, or of the main branch. Only read when the checkout brings commits of another line, see
    branches.merges_other_lines(): the other changes, and a project without a stable stage, need no remote storage.
    """
    if fork.preview or not branches.merges_other_lines(project, fork, numbered):
        return None
    commit = _release(project, numbered, "the checkout merges the work of another line")
    return commit if commit and branches.incorporates(project, commit, numbered) else None


def _lifting(project: Project) -> bool:
    """Return whether the current commit lifts an embargo, see _check_lift(): its only parent declares the embargo whose
    name the commit declares as a maintenance branch.
    """
    parents = (branches.git(project, "rev-parse", "HEAD^@") or "").split()
    lifted = branches.declarations(project).get("maintenance")
    return len(parents) == 1 and lifted is not None and branches.config_at(project, parents[0]).get("embargo") == lifted


def _trusted_main(project: Project, branch: str) -> str:
    """Return the tip of the main branch, origin's as last fetched, or else the local one, whose settings the new
    maintenance or embargo `branch` is checked with, see _check_released(): that of $XCRAFT_MAIN_BRANCH, which CI or
    the hook gives, or else master, never one the checkout names, which a proposal may change. Raise unless it is
    fetched, and its xcraft.toml and the checkout's name it so too.
    """
    default = str(type(project.config).model_fields["main_branch"].default)
    name = os.environ.get("XCRAFT_MAIN_BRANCH") or default
    if not (tip := branches.main_tip(project, name)):
        msg = (
            f"{branch} is a new branch, but {name}, whose settings tell the release it starts from, isn't fetched: "
            "fetch it, or give the main branch with $XCRAFT_MAIN_BRANCH"
        )
        raise BuildIdError(msg)
    if (named := branches.config_at(project, tip).get("main_branch", default)) != name or (
        project.config.main_branch != name
    ):
        msg = (
            f"{branch} is a new branch, but the main branch is {name}, which $XCRAFT_MAIN_BRANCH or the default tell, "
            f"while its xcraft.toml names {named}, and the checkout {project.config.main_branch}"
        )
        raise BuildIdError(msg)
    return tip


def _check_released(project: Project, fork: branches.Fork, numbered: str) -> str | None:
    """Check that a push to a maintenance or embargo branch, whose builds are final ones, has the release users have,
    see _release(), and return it: a new branch starts from its commit, as xcraft branch does, with the settings of the
    main branch, as last fetched, see _trusted_main(); an existing one, with the settings of `numbered`, the branch
    before the push, merged it, before the final tests of its builds. The lift of an embargo keeps the builds tested in
    private, see _check_lift(). Pull requests, and the projects without a stable stage, need no remote storage.
    """
    if not fork.maintenance or (new := branches.pushed_to_line(project, fork)) is None or _lifting(project):
        return None
    trusted = _trusted_main(project, fork.branch) if new else numbered
    if not (release := _release(project, trusted, f"this goes to {fork.branch}")):
        return None
    if new and numbered != release:
        msg = (
            f"{fork.branch} is a new branch starting from {numbered[:12]}, but the release, the latest snapshot of the "
            f"stable stage, is {release[:12]}: start it from the release, with xcraft branch"
        )
        raise BuildIdError(msg)
    if not new and not branches.has(project, release):
        msg = (
            f"this goes to {fork.branch}, but doesn't merge {release[:12]}, the release, the latest snapshot of the "
            "stable stage: merge it before the final builds"
        )
        raise BuildIdError(msg)
    return release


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


def _check_line(project: Project, ids: dict[str, BuildId]) -> None:
    """Check that xcraft.toml declares the line of the official branch the checkout goes to, see _check_destination(),
    or else of the official commit it is, and, out of a preview, that no build ID is of a preview.
    """
    target = _check_destination(project)
    head = branches.git(project, "rev-parse", "-q", "--verify", "HEAD")
    if not (owner := target or (head and branches.owner(project, head))):
        return
    if not target:
        _check_declaration(project, owner)
    if owner not in branches.previews(project) and (previewed := sorted(n for n, i in ids.items() if i.preview)):
        msg = (
            f"the build IDs of {', '.join(previewed)} on {owner} are of a preview, whose builds are above "
            f"{owner}'s: its changes land on {owner} by branches of their own, rather than by a merge of the preview"
        )
        raise BuildIdError(msg)


def _kept(project: Project, name: str, i: BuildId, key: str, was: BuildId, old: str) -> str | None:
    """Return what is wrong with the build ID `i` of `name`, of build `key`, keeping `was`, the same build of the tip
    `old` a rewrite replaces, see check_rewrite(), or None. It is built from the sources, or reuses `was` as it did, or
    for them when they didn't change since `old`, like a reuse with xcraft reuse after a change of its dependencies.
    """
    if (i.accepts, i.reused) == (was.accepts, was.reused) and i.matches(key):
        return None
    if i.key == key:
        return (
            f"{name} +b{i.build} is built from its sources, but accepts another key: remove it" if i.accepts else None
        )
    if i.accepts != key:
        return f"{name} +b{i.build} is the build of other sources, or other dependencies"
    if directory_changed(project, name, old):
        return (
            f"{name} +b{i.build} is reused, but the package changed since {old[:12]}, the branch rewritten: a package "
            "changed itself gets a new build"
        )
    return None


def _rewritten(name: str, i: BuildId, key: str, old: tuple[Builds, ...], fork: branches.Fork) -> str | None:
    """Return what is wrong with the build ID `i` of `name`, of build `key`, a build the build IDs and history `old`
    don't have, rewriting them, see check_rewrite(), or None.
    """
    top = _top(_numbers(old, name, i.evr), i.evr or "")
    if top and _ORDER(str(i.build)) <= _ORDER(top):
        return (
            f"{name} +b{i.build} of {i.evr} doesn't upgrade +b{top}, which the branch rewritten has, as its build or "
            "in its history, for another build or one whose key it doesn't keep: take a higher number"
        )
    if i.accepts or i.key != key:
        return f"{name} +b{i.build} is a new build, whose key is that of its sources, reusing none"
    number = int(m.group(1)) if top and (m := BUILD.fullmatch(top)) else 0
    if i.preview or (fork.maintenance and (i.number != number or not i.sub)) or (not fork.maintenance and i.sub):
        line = f"+b{number}.<m>" if fork.maintenance else "+b<n>"
        return f"{name} +b{i.build} isn't a build number of {fork.branch}, {line}"
    return None


def _kept_restore(project: Project, name: str, i: BuildId, was: BuildId, old: str) -> str | None:
    """Return what is wrong with the build ID `i` of `name`, keeping the build `was` of `old` in a rewrite, about the
    build it restores, see check_rewrite(), or None: the same, still verified.
    """
    if was.restored_from != i.restored_from:
        return f"{name} +b{i.build} changes the commit whose build it restores, or drops it"
    why = restore_problem(project, name, i, old)
    return why and f"{name} +b{i.build} restores a build that can't be verified: {why}"


def _new_restore(
    project: Project, name: str, i: BuildId, key: str, snapshots: tuple[Builds, ...], fork: branches.Fork, old: str
) -> str | None:
    """Return what is wrong with the build ID `i` of `name`, of build `key`, restoring a build the branch rewritten at
    `old` doesn't have, see check_rewrite(), or None.
    """
    restores, line = Restores(project), Base({}, fork.maintenance, snapshots, fork.preview, point=old)
    if restores(line, name, i, key, i.evr or "", _top(_numbers(snapshots, name, i.evr), i.evr or "")) == i:
        return None
    why = restores.refused.get(name, "a new restore is of the main branch only")
    return f"{name} +b{i.build} restores no build of {(i.restored_from or '')[:12]}: {why}"


def _check_same_line(project: Project, old: str) -> None:
    """Check that the commit `old`, of the official branch the checkout goes to, declares the same line."""
    before, main = branches.config_at(project, old), project.config.main_branch
    if (was := {k: v for k in branches.DECLARATIONS if isinstance(v := before.get(k), str)}) != (
        now := branches.declarations(project)
    ):
        msg = f"{old[:12]}, the branch the checkout goes to, declares {_setting(was)}, but the checkout {_setting(now)}"
        raise BuildIdError(msg)
    if (was_main := before.get("main_branch", type(project.config).model_fields["main_branch"].default)) != main:
        msg = f'{old[:12]}, the branch the checkout goes to, has main_branch = "{was_main}", but the checkout "{main}"'
        raise BuildIdError(msg)


def _check_rewritable(project: Project, fork: branches.Fork, old: str) -> None:
    """Check that the official branch of `fork` at `old` can be rewritten, see check_rewrite(): the main branch or a
    maintenance one, of the same line as the checkout, sharing history with it, with its xcraft.builds.
    """
    if fork.preview or fork.branch.startswith(branches.PREFIXES["embargo"]):
        msg = f"{fork.branch} can't be rewritten: its builds are above others' or tested in private. Revert instead"
        raise BuildIdError(msg)
    _check_same_line(project, old)
    if not branches.git(project, "merge-base", old, "HEAD"):
        msg = f"the checkout shares no history with {old[:12]}, the branch rewritten: it can't replace it"
        raise BuildIdError(msg)
    if branches.file_at(project, old, builds_path(project).name) is None:
        msg = f"{old[:12]}, the branch rewritten, has no {builds_path(project).name}: its numbers can't be checked"
        raise BuildIdError(msg)


def check_rewrite(project: Project, fork: branches.Fork, old: str, release: str | None = None) -> None:
    """Check the build IDs of the working tree, which replace the official branch of `fork` at `old` without descending
    from it, an exceptional rewrite of unpublished work on the main branch or a maintenance one, see
    docs/build-numbering-design.md: rather than numbered again, they keep or upgrade every number `old` has, and its
    history, of the removed packages too, never giving one to another build; their keys are those of the sources and
    of the build IDs they depend on, or a build of `old` is reused as it was, or for a package unchanged since, see
    _kept(); and a new number is of the line. They may skip numbers. The `release` the checkout newly merges, if any,
    counts as `old` does, and keeps the builds compute() would keep. Raise a
    BuildIdError otherwise, or for a preview, an embargo, or another line than `old`'s.
    """
    _check_rewritable(project, fork, old)
    _check_lift(project)
    # with the release the push merges, whose numbers count too, see _check_released()
    incorporated = [release] if release and branches.incorporates(project, release, old) else []
    commits = [old, *incorporated]
    builds, snapshots = load_builds(project), tuple(_snapshot(project, c) for c in commits)
    _check_line(project, builds.ids)
    inputs = buildkey.Inputs(project, buildkey.directories(project, source_trees=False))
    if missing := sorted(inputs.deps.keys() ^ builds.ids.keys()):
        msg = f"the build IDs don't match the packages: {', '.join(missing)}. Run xcraft build --ids"
        raise BuildIdError(msg)
    problems = []
    for component in components(inputs.deps):
        of = inputs.of(component, builds.ids)
        for name in sorted(component):
            i, key, evr = builds.ids[name], buildkey.key(of, name), _evr(project, name)
            if not i.evr or (evr and i.evr != evr):
                problems.append(
                    f"{name} has the epoch-version-release {i.evr or 'none'} rather than {evr}, of its spec"
                )
            elif was := next(
                (w for w in _keepable(snapshots, name, i.evr, snapshots[0].ids.get(name))[2] if w.same(i)), None
            ):
                # of the tip replaced, or else of the release
                commit = next(c for c, s in zip(commits, snapshots, strict=True) if was.same(s.ids.get(name)))
                problems += filter(
                    None, [_kept(project, name, i, key, was, commit), _kept_restore(project, name, i, was, old)]
                )
            elif i.restored_from:  # an older build of the main branch, see Restores
                problems += filter(None, [_new_restore(project, name, i, key, snapshots, fork, old)])
            else:
                problems += filter(None, [_rewritten(name, i, key, snapshots, fork)])
    numbered = history(snapshots, builds.ids)
    if moved := sorted(n for n in numbered.keys() | builds.history.keys() if numbered.get(n) != builds.history.get(n)):
        problems.append(
            f"the history of the build numbers of {', '.join(moved)} isn't that of {old[:12]}, the branch rewritten, "
            "and of the build IDs"
        )
    if problems:
        msg = f"the build IDs can't rewrite {fork.branch} at {old[:12]}: " + "; ".join(problems)
        raise BuildIdError(msg)


def check_against(project: Project, rev: str) -> bool:
    """Check the build IDs of the working tree going to the official branch of the line at `rev`, without changing
    them: as --locked does after a push from `rev` when the checkout descends from it, see update(), otherwise as a
    rewrite of it, see check_rewrite(). Return whether it is a rewrite.
    """
    if not (fork := branches.fork_point(project)):
        msg = "checking the build IDs against a commit needs the branch of the line, in a git repository"
        raise BuildIdError(msg)
    old = branches.fetched(project, rev, "the branch rewritten")
    _check_same_line(project, old)
    if branches.git(project, "merge-base", "--is-ancestor", old, "HEAD") is not None:
        project.frozen = True
        update(project, previous=old)
        return False
    check_rewrite(project, fork, old)
    return True


def update(
    project: Project,
    reuse: Callable[[str, dict[str, BuildId]], Reused | None] | None = None,
    hashes: dict[str, str] | None = None,
    ids: dict[str, BuildId] | None = None,
    previous: str | None = None,
) -> list[str]:
    """Write the build IDs `ids`, or computed, see compute(), with the history of the build numbers, see history(), and
    return the packages whose build IDs or history changed: the history changes neither the keys nor the builds. Fail
    when the project is frozen and they would change, or their history, which --locked computes again from the accepted
    commits, never trusting the file's; or when it lifts an embargo with other changes, see _check_lift(), or goes to
    another line, see _check_line(), or a maintenance or embargo branch without the release, see _check_released().
    `previous` is the commit before a push, see base(). A rewrite of the official
    branch, see branches.displaced(), only checks them, see check_rewrite(), and so does a promotion, see
    check_recorded().
    """
    if project.promoted:
        check_recorded(project)
        return []
    if not previous and (point := branches.fork_point(project)) and (old := branches.displaced(project, point)):
        check_rewrite(project, point, old, _check_released(project, point, old))
        return []
    fork, builds, restores = base(project, previous), load_builds(project), Restores(project)
    if ids is None:
        hashes = hashes or buildkey.directories(project, source_trees=False)
        ids = compute(project, fork, hashes, reuse=reuse, restores=restores)
    for name, why in sorted(restores.refused.items()):
        warn(f"{name} restores no build: {why}")
    numbered = history(fork.snapshots if fork else (builds,), ids)
    changed = sorted(name for name in ids.keys() | builds.ids.keys() if ids.get(name) != builds.ids.get(name))
    moved = sorted(n for n in numbered.keys() | builds.history.keys() if numbered.get(n) != builds.history.get(n))
    if project.frozen:
        _check_lift(project)
        _check_line(project, builds.ids)
        if fork and fork.numbered and (point := branches.fork_point(project)):
            _check_released(project, point, fork.numbered)
        if changed:
            msg = f"the build IDs would change, but --locked forbids it: {', '.join(changed)}"
            raise LockedBuildIdError(msg)
        if moved:
            msg = (
                f"the history of the build numbers would change, but --locked forbids it: {', '.join(moved)}. xcraft "
                "build --ids computes it again from the commit the builds are numbered from"
            )
            raise LockedBuildIdError(msg)
    if changed or moved:
        with project.exclusive():
            builds = load_builds(project)
            builds.ids, builds.history = ids, numbered
            save_builds(project, builds)
    return sorted({*changed, *moved})


def check_published_numbers(project: Project, commit: str) -> None:
    """Check that the build IDs of the checkout keep the numbers `commit` has, published on the stable stage, which
    hosts never see go back: for each epoch-version-release of each package in its build IDs or history, those of the
    packages removed too, one at least as high. Raise when `commit` has no xcraft.builds to check them.
    """
    if (text := branches.file_at(project, commit, name := builds_path(project).name)) is None:
        msg = f"{commit[:12]}, published on the stable stage, has no {name}, so its build numbers can't be checked"
        raise BuildIdError(msg)
    published, builds = parse_builds(text), load_builds(project)
    lost = []
    for package in sorted(published.ids.keys() | published.history.keys()):
        numbers = _numbers((builds,), package, None)
        for evr, number in _numbers((published,), package, None).items():
            if (top := _top(numbers, evr)) is None or _ORDER(top) < _ORDER(number):
                lost.append(f"{package} {evr} +b{number}" + (f" (+b{top})" if top else ""))
    if lost:
        msg = (
            f"the build IDs lose or lower numbers {commit[:12]} published on the stable stage, which hosts may have, "
            f"and would see go back: {', '.join(lost)}. Keep them, in the build IDs or their history"
        )
        raise BuildIdError(msg)


def check_recorded(project: Project) -> None:
    """Check the build IDs of the checkout as recorded, for a promotion, which numbers nothing, see Project.promoted:
    one for each package, of the key of its sources and of the build IDs it depends on, or reusing a build for it, of
    the epoch-version-release of its spec, and of the preview xcraft.toml declares, if any.
    """
    builds, head = load_builds(project), branches.git(project, "rev-parse", "HEAD") or ""
    inputs = buildkey.Inputs(project, buildkey.directories(project, source_trees=False))
    if missing := sorted(inputs.deps.keys() ^ builds.ids.keys()):
        msg = f"the build IDs don't match the packages: {', '.join(missing)}. Run xcraft build --ids on their line"
        raise BuildIdError(msg)
    problems = []
    for component in components(inputs.deps):
        of = inputs.of(component, builds.ids)
        for name in sorted(component):
            i, evr = builds.ids[name], _evr(project, name)
            if not i.matches(buildkey.key(of, name)):
                problems.append(f"{name} +b{i.build} is the build of other sources, or other dependencies")
            if evr and i.evr != evr:
                problems.append(
                    f"{name} has the epoch-version-release {i.evr or 'none'} rather than {evr}, of its spec"
                )
            if i.restored_from and (why := restore_problem(project, name, i, head)):
                problems.append(f"{name} +b{i.build} restores a build that can't be verified: {why}")
            if i.preview and i.preview != project.config.preview:
                problems.append(f"{name} +b{i.build} is of the preview {i.preview}, which xcraft.toml doesn't declare")
    if problems:
        msg = "the build IDs aren't those of the checkout, which a promotion publishes as recorded: " + "; ".join(
            problems
        )
        raise BuildIdError(msg)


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


def restore_problem(project: Project, name: str, i: BuildId, point: str) -> str | None:
    """Return why the build ID `i` of `name` isn't the build it restores, see BuildId.restored_from, or None: that of
    its commit, on the first-parent line of `point`, of the same number, key and epoch-version-release. The key it
    accepts is checked as a reuse once it is accepted, see Restores for a new restore.
    """
    if not (commit := i.restored_from):
        return None
    if not branches.on_first_parent(project, commit, point):
        if branches.git(project, "rev-parse", "--is-shallow-repository") == "true" or not branches.git(
            project, "rev-parse", "-q", "--verify", f"{commit}^{{commit}}"
        ):
            return f"{commit[:12]} isn't fetched, with the history down to it: fetch it, with git fetch --unshallow"
        return f"{commit[:12]} isn't a commit of the first-parent line of {point[:12]}"
    old = _at(project, commit).get(name)
    if not old or old.sub or old.preview or (old.order, old.key, old.evr) != (i.order, i.key, i.evr):
        return f"{commit[:12]} has no build +b{i.build} of {name} of its key"
    return None


@dataclass
class Restores:
    """The restores of the builds of the main branch's history, see docs/build-numbering-design.md, for compute():
    those the build IDs record, see BuildId.restored_from, and, with a `commit`, its builds of `names`, or of all the
    packages, those of their keys, which `available` tells the storage has. Its builds accepting the keys are only
    restored for `names`. Why the build IDs recorded, or `names`, restore no build goes in `refused`, the packages
    whose builds of `commit` accept their keys in `accepting`, and those it lacks in `unavailable`.
    """

    project: Project
    commit: str | None = None
    names: list[str] | None = None
    available: Callable[[str, BuildId], bool] | None = None
    refused: dict[str, str] = field(default_factory=dict)
    accepting: set[str] = field(default_factory=set)
    unavailable: set[str] = field(default_factory=set)

    def __call__(
        self, fork: Base, name: str, recorded: BuildId | None, key: str, evr: str, top: str | None
    ) -> BuildId | None:
        """Return the build `name` restores, of build `key` and epoch-version-release `evr`, below its `top` number,
        whose build ID is `recorded`.
        """
        if fork.maintenance or fork.preview or not fork.point:
            return None
        if found := self._chosen(fork.point, name, key, evr, top):
            return found
        if not recorded or not recorded.restored_from:
            return None
        if recorded.restored_from == self.commit and name in self.unavailable:  # chosen again, lacking
            return None
        found = self._restored(fork.point, name, recorded, key, evr, top, approved=recorded.reused == "manual")
        if isinstance(found, str):
            self.refused[name] = found
        return found if isinstance(found, BuildId) else None

    def _chosen(self, point: str, name: str, key: str, evr: str, top: str | None) -> BuildId | None:
        """Return the build of `commit` that `name` restores, when chosen, and the storage has it."""
        if not self.commit or (self.names is not None and name not in self.names):
            return None
        if not (old := _at(self.project, self.commit).get(name)):
            return None
        reuse = {"accepts": None, "reused": None} if old.key == key or not old.accepts else {"reused": "manual"}
        candidate = old.model_copy(update={"restored_from": self.commit, **reuse})
        found = self._restored(point, name, candidate, key, evr, top, approved=bool(self.names))
        if isinstance(found, str):
            if self.names:
                self.refused[name] = found
            return None
        if self.available and not self.available(name, found):
            self.unavailable.add(name)
            return None
        return found

    def _restored(
        self, point: str, name: str, i: BuildId, key: str, evr: str, top: str | None, *, approved: bool
    ) -> BuildId | str:
        """Return the build ID `i` restoring a build of `name`, or why it doesn't: `approved` by a maintainer for a
        build accepting the key, while the package is the same.
        """
        if why := restore_problem(self.project, name, i, point):
            return why
        if not i.evr or not _alike(i.evr, evr) or not top or _ORDER(str(i.build)) > _ORDER(top):
            return f"+b{i.build} isn't a build of {evr} below the highest one, +b{top}"
        # a build accepting the key accepted it already, at the commit
        if not i.matches(key) or (i.accepts and i.accepts != _at(self.project, i.restored_from or "")[name].accepts):
            return f"+b{i.build} is the build of other sources, or other dependencies"
        if i.accepts and not approved:
            self.accepting.add(name)
            return f"+b{i.build} only accepts its key, which a maintainer approves by name"
        if i.accepts and directory_changed(self.project, name, i.restored_from or ""):
            return f"it changed since {(i.restored_from or '')[:12]}, so a build accepting its key can't be restored"
        return i


def _keepable(
    snapshots: tuple[Builds, ...], name: str, evr: str, known: BuildId | None
) -> tuple[str | None, bool, list[BuildId]]:
    """Return the highest number of `name` at `evr` in `snapshots`, whether `known`, the build of the first one, is
    kept, and the builds kept: that one, then those of the other snapshots at the highest number, see compute().
    """
    top = _top(_numbers(snapshots, name, evr), evr)
    # the builds of the other snapshots at the highest number, like a release
    at_top = [i for s in snapshots[1:] if (i := s.ids.get(name)) and _alike(i.evr or evr, evr) and str(i.build) == top]
    # the build of the line, at the highest number or below, unless another snapshot raised it, or has that number too,
    # for another build: that of a release is the one hosts may have
    own = bool(
        known
        and _alike(known.evr or evr, evr)
        and _top(_numbers(snapshots[:1], name, evr), evr) == top
        and (
            _top(_numbers(snapshots[1:], name, evr), evr) != top
            or any(known.same(s.ids.get(name)) for s in snapshots[1:])
        )
    )
    return top, own, [*filter(None, [known if own else None]), *at_top]


def compute(
    project: Project,
    fork: Base | None,
    hashes: dict[str, str] | None = None,
    reuse: Callable[[str, dict[str, BuildId]], Reused | None] | None = None,
    shown: dict[str, dict[str, list[object]]] | None = None,
    inputs: buildkey.Inputs | None = None,
    restores: Restores | None = None,
) -> dict[str, BuildId]:
    """Return the build ID of each package, numbered against `fork`, see base(), with the `hashes` of the package
    directories, by default those of now. The inputs of the keys go in `shown`, if given.

    For the epoch-version-release of its spec, a package keeps or takes a build ID of the snapshots of `fork` at the
    highest number they have, see _numbers(), while it has its key, or reuses its build; or the build ID of the first
    snapshot, below, while no other snapshot raised that number, like one restored. Otherwise, on the main branch, it
    restores an older build of its history, of its key, see Restores, by default those the build IDs record; a package
    `reuse` takes reuses that build, and the others get the next number, see _next(). So the numbers never depend on
    the commits between the snapshots, nor on how often they are computed.

    Without the main branch, the numbers are those of the working tree, 1 for new packages.
    """
    inputs, current = inputs or buildkey.Inputs(project, hashes), read(project)
    snapshots, restores = fork.snapshots if fork else (), restores or Restores(project)
    ids: dict[str, BuildId] = {}
    for component in components(inputs.deps):  # the dependencies first
        of = inputs.of(component, ids)
        for name in sorted(component):
            key = buildkey.key(of, name)
            if shown is not None:
                shown[name] = of
            known = snapshots[0].ids.get(name) if snapshots else current.get(name)
            evr = _evr(project, name) or (known.evr if known else None) or ""
            if fork is None:
                found = known if known and known.matches(key) else None
                number, sub = (known.number, known.sub) if known else (1, 0)
                ids[name] = found or BuildId(number=number, sub=sub, key=key, evr=evr or None)
            else:
                top, own, kept = _keepable(snapshots, name, evr, known)
                # still a reuse of the line's build, which only takes the key it accepts, and how, while the package
                # didn't change itself since the commit it is numbered from
                if (
                    (i := current.get(name))
                    and i.accepts
                    and (k := next((k for k in kept if i.same(k)), None))
                    and not (fork.numbered and directory_changed(project, name, fork.numbered))
                ):
                    kept.append(k.model_copy(update={"accepts": i.accepts, "reused": i.reused}))
                found = next((i for i in kept if i.matches(key)), None)
                if found and fork.point and (why := restore_problem(project, name, found, fork.point)):
                    msg = f"{name} +b{found.build}, accepted, restores a build that can't be verified: {why}"
                    raise BuildIdError(msg)
                if found := found or restores(fork, name, current.get(name), key, evr, top):
                    ids[name] = found
                elif known and own and reuse and (reused := reuse(name, ids)):
                    ids[name] = known.model_copy(update={"accepts": key, "reused": reused})
                else:
                    ids[name] = _next(top, fork).model_copy(update={"key": key})
            # with its epoch-version-release, if given before it was recorded: that of its spec, of the same key
            if evr and not ids[name].evr:
                ids[name] = ids[name].model_copy(update={"evr": evr})
    return ids


def proposed(fork: Base | None, ids: dict[str, BuildId]) -> set[str]:
    """Return the packages whose build ID isn't the fork's: those of development builds, none without the main branch.
    A reused build is the main branch's, and so is a restored one, of its history.
    """
    return (
        {name for name, i in ids.items() if not i.same(fork.ids.get(name)) and not i.restored_from} if fork else set()
    )


def final_only(project: Project) -> bool:
    """Return whether the builds of the checkout are all final ones, without computing their IDs: out of a git
    repository, without the main branch, or on it without changes.
    """
    return branches.fork_point(project) is None or (
        branches.official(project) and not branches.git(project, "status", "--porcelain")
    )
