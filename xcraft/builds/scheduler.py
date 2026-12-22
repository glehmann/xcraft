"""Building packages in the build environment, against a local repository of their cached builds."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, NamedTuple

from rich.markup import escape
from rich.text import Text

from xcraft import branches
from xcraft.buildenv import container, pinned, resolution
from xcraft.buildenv.buildlock import load_builds
from xcraft.buildenv.container import ContainerError, built_image
from xcraft.buildenv.graph import build_order, dep_names, dependents, providers, reachable
from xcraft.buildenv.lock import lock_path
from xcraft.buildenv.rpmsign import sign_rpms
from xcraft.builds import buildid, buildkey, ccache, checks, lint, progress
from xcraft.builds.cache import (
    NOCHECK,
    BuildError,
    build_path,
    build_signers,
    cache_keys,
    cached_build,
    deps_repo,
    is_dev_build,
    previous_duration,
    release_suffix,
    remove_unusable_builds,
    signed_build_dir,
    unchecked,
    usable_build,
    write_build_manifest,
    write_build_repodata,
)
from xcraft.builds.checks import (
    BuildRootChangedError,
    differing_records,
    note_kept_waits,
    record_build,
    record_dynamic,
    record_rpm_deps,
    resolved_root,
)
from xcraft.builds.devbuilds import dev_keys, keep_built
from xcraft.builds.rpmbuild import build_container, prepare_tree, remove_tree, root_replacements, run_build
from xcraft.display import (
    COMMAND,
    Board,
    Transfer,
    activity,
    board,
    console,
    diagnostics,
    duration,
    for_package,
    hint,
    in_ci,
    log_step,
    messages,
    print_log_lines,
    tagged,
    warn,
)
from xcraft.packaging import links, release
from xcraft.packaging.specs import hash_dir, main_spec
from xcraft.process import log, read_tail, thread_pool
from xcraft.project import Project, write_atomically
from xcraft.signing import KEY_FILE, run_signer
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from xcraft.buildenv.buildlock import BuildId
    from xcraft.buildenv.localrepo import LocalRepo

Status = Literal["cached", "stored", "fetched", "built", "reused", "failed", "skipped", "again"]
"""What became of a package in a build: stored, in the remote storage only, see Fetch; again, to build again."""
Fetch = Literal["all", "needed", "none"]
"""What the builds fetch from the remote storage: all they can, the dependencies of those to build only, or nothing."""
Lint = Literal["off", "warn", "fail"]
"""What rpmlint does for the development builds: nothing, to build faster, show its errors and name their packages at
the end, or fail them on its errors, as it always does the final builds."""


@dataclass
class Result:
    """Outcome of a package in a build."""

    name: str
    status: Status

    @property
    def failed(self) -> bool:
        """Whether it is not built: failed, skipped, or still to build again."""
        return self.status in ("failed", "skipped", "again")


class Plan(NamedTuple):
    """The builds in their order, those to build, those only in the remote storage, and those of them to fetch."""

    order: list[str]
    to_build: list[str]
    stored: set[str]
    fetched: set[str]


@contextmanager
def _shown(
    project: Project, name: str, tag: int, step: str, *, whole: bool = False
) -> Generator[Callable[[str], None]]:
    """Yield the function showing the build log of `name`, line by line: whole with `whole`, or else its errors and
    warnings, on the board, and in CI at its start, with its `step` like 3/12, and every minute.
    """
    if whole:
        yield tagged(name, tag, console)
        return
    if in_ci():  # its start, which its activity does not show there, after the name of the package
        tagged(name, tag)(f"building ({step})")
    with activity(
        name,
        expected=previous_duration(project, name),
        still="building",
        announced=False,
        shown=tagged(name, tag),
    ) as progress:
        diagnose = diagnostics(tagged(name, tag))

        def on_line(line: str) -> None:
            progress(line)
            diagnose(line)

        yield on_line


FETCHES = 4
"""The builds downloaded at once, each downloading its files concurrently too."""


def fetch_build(
    project: Project,
    name: str,
    key: str,
    on_line: Callable[[str], None] | None = None,
    transfer: Transfer | None = None,
) -> bool:
    """Download the build of `name` with `key` from the remote storage, and return whether it has one: shown by
    `transfer`, or else by `on_line`, or else by an activity of its own.
    """
    quiet = on_line is not None or transfer is not None
    with nullcontext(on_line or (lambda _: None)) if quiet else activity(f"downloading the build of {name}") as shown:
        return any(
            trees.fetch_tree(
                project,
                build_path(project, name, key, f),
                signed_build_dir(project, f, name, key),
                shown,
                f,
                transfer=transfer,
                shown_as=name,
                keep=True,
            )
            for f in build_signers(project)
        )


def build_size(project: Project, name: str, key: str) -> int | None:
    """Return the size of the build of `name` with `key` in the remote storage, or None without one."""
    return next(
        (
            size
            for f in build_signers(project)
            if (size := trees.tree_size(project, build_path(project, name, key, f), f)) is not None
        ),
        None,
    )


def _fetched_builds(project: Project, names: list[str], keys: dict[str, str]) -> set[str]:
    """Download the builds of `names` concurrently, and return those found, by `<name>/<key>`: the others are asked
    again one by one.
    """

    def fetched(name: str) -> bool:
        on_line(name)
        try:
            return fetch_build(project, name, keys[name], lambda _: None)
        except remote.RemoteError:
            return False

    with (
        activity(f"downloading the builds of {len(names)} packages", log=True) as on_line,
        thread_pool(FETCHES) as pool,
    ):
        return {f"{n}/{keys[n]}" for n, found in zip(names, pool.map(fetched, names), strict=True) if found}


def _stored_build(project: Project, name: str, key: str) -> bool:
    return any(trees.tree_available(project, build_path(project, name, key, f), f) for f in build_signers(project))


def _hint_ended_reuses(project: Project, before: dict[str, BuildId], ids: dict[str, BuildId]) -> None:
    """Hint at keeping the builds of the main branch reused by a choice of the maintainer, which `before` reused and
    `ids` no longer do, though the package directories did not change.
    """
    if not (fork := buildid.base(project)) or not (point := branches.fork_point(project)):
        return
    if ended := sorted(
        name
        for name, f in fork.ids.items()
        if f.reused == "manual"
        and f.same(before.get(name))
        and not f.same(ids.get(name))
        and name in ids
        and not buildid.directory_changed(project, name, point.commit)
    ):
        one = len(ended) == 1
        hint(
            f"{', '.join(ended)} no longer {'reuses its build' if one else 'reuse their builds'} of "
            f"{branches.fork_branch(project)}: when the changes don't need a rebuild, ",
            f"xcraft reuse {' '.join(ended)}",
            f" keeps {'it' if one else 'them'}",
        )


def _warn_unbumped(project: Project, names: list[str], ids: dict[str, BuildId]) -> None:
    """Warn of the packages of `names` whose changelog changed since the main branch, but not their release in `ids`:
    their builds would have the release of the main branch's, for other changes.
    """
    if not (fork := buildid.base(project)):
        return
    for name in names:
        evr = (i := ids.get(name)) and i.evr
        if (
            evr
            and (f := fork.ids.get(name))
            and f.evr == evr
            and release.changelog_changed(project, main_spec(project.package_dirs[name]))
        ):
            warn(
                f"{name}: its changelog changed since {branches.fork_branch(project)}, but not its release, {evr}, so "
                f"its builds would have the release of those of {branches.fork_branch(project)}, for other changes"
            )
            hint("bump it, once in the branch: ", f"xcraft bump {name}")


def update_build_ids(project: Project) -> list[str]:
    """Update the build IDs, see xcraft.builds.buildid, and show and return the packages changed, those whose history of
    the build numbers only changed too.
    """
    before, conflicted = buildid.read(project), sorted(project.conflicted)
    if changed := buildid.update(project):
        ids = buildid.read(project)
        renumbered = [n for n in changed if ids.get(n) != before.get(n)]
        shown = [f"{n} +b{ids[n].build}" if n in ids else f"{n} removed" for n in renumbered]
        shown += [f"{n} history" for n in changed if n not in renumbered]
        console.print(f"updated the build IDs: {', '.join(shown)}")
        if conflicted:
            console.print(f"resolved the merge conflicts of xcraft.builds: {', '.join(conflicted)} numbered again")
            project.conflicted.clear()
        _hint_ended_reuses(project, before, ids)
        _warn_unbumped(project, renumbered, ids)
    return changed


def _warn_waiting(project: Project, names: list[str], keys: dict[str, str], dev: str | None) -> None:
    """Warn about the binary packages of the packages `names` whose requirements, which rpm generated, wait for builds
    of ours: xcraft.builds keeps what they were before, out of date when they changed. The hint gives the commands that
    check them: fetching the builds missing among the packages of ours they require, directly or not, through the
    builds there too, when there is a remote storage and they are not development builds; building the others, and
    then the packages waiting, whose records the builds there now let resolve.
    """
    owners = {b.name: n for n in names if n in project.parsed for b in project.parsed[n].binaries}
    if not (waits := {b: missing for b, missing in project.waits.items() if b in owners}):
        return
    by_capability = providers(project.packages)
    waiting = sorted({owners[b] for b in waits})
    waited = sorted({p for missing in waits.values() for c in missing for p in by_capability.get(c, ())})
    requires = {
        n: {p for b in package.binaries for r in b.requires for d in dep_names(r) for p in by_capability.get(d, ())}
        for n, package in project.packages.items()
    }
    unbuilt = {
        n for n in reachable(requires, [*waiting, *waited]) if n in keys and not usable_build(project, n, keys[n])
    }
    for name in waiting:
        binaries = sorted(b for b in waits if owners[b] == name)
        of = name if binaries == [name] else f"{', '.join(binaries)}, built by {name}"
        needed = sorted({p for b in binaries for c in waits[b] for p in by_capability.get(c, ())})
        outdated = "xcraft.builds may be out of date"
        if lacking := [n for n in needed if n in unbuilt]:
            why = f"missing build{'s' if len(lacking) > 1 else ''} of {', '.join(lacking)}"
        elif not needed:  # what provided it gone since
            why = f"no known provider of {', '.join(sorted({c for b in binaries for c in waits[b]}))}"
        else:  # there since
            many = len(needed) > 1
            why = f"the build{'s' if many else ''} of {', '.join(needed)} {'were' if many else 'was'} missing when"
            outdated = "they were recorded, so xcraft.builds may be out of date"
        warn(f"couldn't check the dependencies of {of}: {why}\n         {outdated}")
    fetched = sorted(n for n in unbuilt if not is_dev_build(keys[n])) if project.config.remote else []
    built = [*sorted(unbuilt - set(fetched)), *waiting]
    arch = _arch_option(project)
    commands = [
        # the final builds of the packages under development too, with --final
        *([f"xcraft fetch builds{arch}{' --final' if dev is None else ''} {' '.join(fetched)}"] if fetched else []),
        f"xcraft build{_options(project, dev)} {' '.join(built)}",
    ]
    hint("" if unbuilt else "check them again with ", commands[0])
    for command in commands[1:]:
        messages.print(Text.assemble("      ", (command, COMMAND)))


def _arch_option(project: Project) -> str:
    """Return the option of the commands for the architecture of `project`, when it is not the default one."""
    return "" if project.arch == Project.find().arch else f" --arch {project.arch}"


def _options(project: Project, dev: str | None) -> str:
    """Return the options of xcraft build for the architecture of `project` and the builds of `dev`, or final ones
    without it, as the command giving them: --final, or --dev, but for the default name of the development builds.
    """
    return _arch_option(project) + (" --final" if dev is None else "" if dev == "dev" else f" --dev {dev}")


def warn_unchecked(project: Project, dev: str | None) -> None:
    """Warn about the dependencies that rpm generated and the lock of the builds does not have, or cannot check, for
    xcraft build --ids, from what the cached builds kept: those differing from the lock, those waiting for builds of
    ours, and those of the packages the branch changed, without builds there. The builds of the current keys count,
    final or of `dev`. Those waiting for builds there now, like fetched ones, are resolved again first, as xcraft build
    does.
    """
    hashes = buildkey.directories(project)
    keys = dev_keys(project, None, hashes)[0]
    dev_keyed = dev_keys(project, dev, hashes)[0] if dev else keys
    keys = {n: k if usable_build(project, n, k) else dev_keyed[n] for n, k in keys.items()}
    builds = {n: build for n, k in keys.items() if (build := usable_build(project, n, k))}
    note_kept_waits(project, builds)
    by_capability = providers(project.packages)
    ready = sorted(
        {
            n
            for n in builds
            if n in project.parsed
            for b in project.parsed[n].binaries
            if any(by_capability.get(c, set()) & builds.keys() for c in project.waits.get(b.name, ()))
        }
    )
    if ready and record_rpm_deps(project, ready, keys, quiet=True) and not project.frozen:
        console.print(f"updated the dependencies of {', '.join(ready)} in xcraft.builds")
    if differing := differing_records(project, keys):
        many = len(differing) > 1
        warn(
            f"the dependencies recorded for {', '.join(differing)} in xcraft.builds\n         differ from those of "
            f"{'their cached builds' if many else 'its cached build'} on {project.arch}"
        )
        hint("update them with ", f"xcraft build{_options(project, dev)} {' '.join(differing)}")
    _warn_waiting(project, sorted(builds), keys, dev)
    _hint_unbuilt(project, builds, dev)


def _hint_unbuilt(project: Project, builds: dict[str, Path], dev: str | None) -> None:
    """Hint at the packages whose directories the branch changed, new ones too, without `builds` there: only their
    builds find their dependencies. Those whose build IDs changed for others only are left to CI, unnamed.
    """
    if not (base := buildid.base(project)) or not (fork := branches.fork_point(project)):
        return
    # those built on this architecture: the build IDs and the keys cover the others too
    unbuilt = sorted(
        n
        for n, i in buildid.read(project).items()
        if n in project.packages and n not in builds and not i.same(base.ids.get(n))
    )
    # as the keys see it, for those only
    if not (changed := [n for n in unbuilt if n not in base.ids or buildid.directory_changed(project, n, fork.commit)]):
        return
    command = f"xcraft build{_options(project, dev)} {' '.join(changed)}"
    hint(
        f"the dependencies of {', '.join(changed)} in xcraft.builds may be out of date: use ",
        command,
        " to update them",
    )


def _record_cached(project: Project, dev: str | None, hashes: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Return the keys and the development suffixes of `hashes`, after recording what rpm generated for the cached
    builds: restored from what they kept, rather than resolved again.
    """
    for _ in range(5):
        keys, autorev = dev_keys(project, dev, hashes)
        cached = [n for n, k in keys.items() if usable_build(project, n, k)]
        if not record_rpm_deps(project, cached, keys, quiet=True, loose=True):
            return keys, autorev
        resolution.prepare(project)  # for what they recorded
    msg = "the build keys keep changing with what the cached builds recorded. Run again."
    raise BuildError(msg)


def _availability(project: Project, names: list[str], keys: dict[str, str]) -> dict[str, bool]:
    with thread_pool(remote.REQUESTS) as pool:
        found = pool.map(lambda name: _stored_build(project, name, keys[name]), names)
        return dict(zip(names, found, strict=True))


def planned(
    project: Project,
    targets: list[str],
    *,
    with_deps: bool = True,
    dev: str | None = None,
    nocheck: bool = False,
    fetch: Fetch = "all",
) -> Plan:
    """Return the plan of the builds of `targets` and, with `with_deps`, of what they need, see build()."""
    if dev is None:
        links.check_none(project, "final builds")
    keys, autorev = _record_cached(project, dev, buildkey.directories(project))
    order = build_order(project.planned_deps, targets, with_deps=with_deps)
    to_build = [
        n
        for n in order
        if not usable_build(project, n, keys[n]) or (unchecked(project, n, keys[n]) and not (nocheck and n in autorev))
    ]
    stored = set()
    if fetch != "none" and project.config.remote:
        # the development builds are made, never fetched, as by build()
        names = [n for n in to_build if n not in autorev]
        try:
            stored = {name for name, found in _availability(project, names, keys).items() if found}
        except remote.RemoteError as e:
            warn(
                "the builds of the remote storage can't be checked, so the missing builds are planned as local "
                f"builds: {escape(str(e))}"
            )
        to_build = [name for name in to_build if name not in stored]
    needed = reachable(project.planned_deps, {d for n in to_build for d in project.planned_deps[n]})
    return Plan(order, to_build, stored, stored if fetch == "all" else stored & needed)


def stored(project: Project, names: list[str], keys: dict[str, str]) -> dict[str, bool]:
    """Return remote availability by package name. On failure return an empty dict so the scheduler can ask again
    for each build when it needs it.
    """
    try:
        return _availability(project, names, keys)
    except remote.RemoteError:
        return {}


def hint_unbuilt_dependents(project: Project, names: list[str], dev: str | None) -> None:
    """Hint at building the packages built against `names`, which xcraft repo, iso and boot leave unbuilt, when their
    builds are neither cached nor in the remote storage.
    """
    if not names or not (built_against := dependents(project.deps, names) - set(names)):  # deps prepare the project
        return
    keys = dev_keys(project, dev, buildkey.directories(project))[0]
    unbuilt = [n for n in sorted(built_against) if not cached_build(project, n, keys[n]).exists()]
    if (final := [n for n in unbuilt if not is_dev_build(keys[n])]) and project.config.remote:
        found = stored(project, final, keys)
        unbuilt = [n for n in unbuilt if not found.get(n)]
    if unbuilt:
        hint(
            f"{', '.join(unbuilt)} {'is' if len(unbuilt) == 1 else 'are'} built against {', '.join(sorted(names))} "
            "and not rebuilt: ",
            "xcraft build",
            " before committing",
        )


def missing_builds(project: Project, names: list[str]) -> dict[str, list[str]]:
    """Return the architectures whose builds of `names` are neither cached nor in the remote storage, by name: a reused
    build is never made again, so it fails to build there.
    """
    keys, missing = cache_keys(project), dict[str, list[str]]()
    for platform in project.all_platforms():
        wanted = [
            n
            for n in names
            if n in platform.parsed
            and not platform.parsed[n].excluded
            and not cached_build(platform, n, keys[n]).exists()
        ]
        found = stored(platform, wanted, keys) if wanted and project.config.remote else {}
        for name in wanted:
            if not found.get(name):
                missing.setdefault(name, []).append(platform.arch)
    return missing


def _lock_state(project: Project) -> bytes:
    """Return the content of the lock, and what the builds recorded, which the keys depend on."""
    records = load_builds(project).model_dump_json(exclude={"ids"}).encode()
    return (path.read_bytes() if (path := lock_path(project)).exists() else b"") + records


# It matches a command of the trace of a scriptlet that starts with a macro rpm left as it is. Such a command is never
# one of the shell, so the macro is undefined. Bash quotes the braced macros in its trace, like '%{name}'.
_UNDEFINED_MACRO = re.compile(r"^\++ '?%\{?([A-Za-z_]\w*)")


def _hint_undefined_macros(lines: list[str]) -> None:
    """Hint at the macros the scriptlets in the log `lines` run as commands, which the build root doesn't define."""
    if macros := sorted({m[1] for line in lines if (m := _UNDEFINED_MACRO.match(line))}):
        hint(
            f"{', '.join('%' + m for m in macros)} {'is' if len(macros) == 1 else 'are'} not defined in the build "
            "root: a BuildRequires is missing, or under a %if that is false"
        )


def _show_failure(project: Project, name: str, error: Exception, *, verbose: bool, tag: int) -> None:
    """Show why the build of `name` failed, with the end of its log, and the whole log in CI, folded on GitHub Actions,
    and the macros it runs undefined. Both go among the messages: the CI runner reads stdout and stderr apart, and would
    put the next messages in the middle of a log on stdout.
    """
    console.print(f"[bold red]✗[/] {name}: {escape(str(error))}")
    if not isinstance(error, ContainerError) or not project.log(name).exists():
        return
    lines = read_tail(project.log(name), 16 * 2**20)
    if not verbose:
        if in_ci():
            fold = os.environ.get("GITHUB_ACTIONS") == "true"
            messages.file.write(f"::group::full {name} build log\n" if fold else f"full {name} build log:\n")
            messages.file.write("".join(f"{line}\n" for line in lines) + ("::endgroup::\n" if fold else ""))
        print_log_lines([*log_step(lines)[-40:], Text(f"full log: xcraft log {name}", style="dim")], name, tag)
    _hint_undefined_macros(lines)


@dataclass
class _Started:
    """A build running in a thread of the run: what it needs to be checked and cached once done, on the main thread."""

    name: str
    tree: Path
    repo: LocalRepo
    replace: list[str]
    key: str
    """The key it is built for, which another package reused meanwhile may change, see _checked()."""
    suffix: str
    """The release suffix it is built with: that of its key, or of `compared`."""
    compared: str | None
    """The key of the build of the main branch it is only built to be compared to, see _to_compare()."""
    start: float
    on_line: Callable[[str], None]
    shown: ExitStack
    turn: ExitStack = field(default_factory=ExitStack)
    """Its turn, see progress.turn(), closed once recorded."""
    wall_start: float = field(default_factory=time.time)
    """The wall clock time of `start`, for ccache.note_build()."""


def _default_jobs() -> int:
    """Return how many packages build at once by default: a third of the processors, as a build keeps about 4 of 8 busy
    on average, and one by 4 GiB of memory at most, as each one runs its compilers on all of them, and links large
    packages with LTO.
    """
    try:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    except (ValueError, OSError):  # not known
        memory = 2**10
    return max(1, min(round((os.cpu_count() or 1) / 3), memory // 4))


@dataclass
class _Run:
    """A run of builds of the packages as they were at the start, with the `hashes` of their directories. The `keys` and
    the suffixes `autorev` follow the lock, which the builds change.
    """

    project: Project
    hashes: dict[str, str]
    keys: dict[str, str]
    autorev: dict[str, str]
    dev: str | None = None
    nocheck: bool = False
    verbose: bool = False
    fetch: Fetch = "all"
    build_missing: bool = True
    lint: Lint = "warn"
    reuse: bool = True
    """Whether the rebuilds the same as the builds of the main branch reuse those."""
    dune_cache: bool = False
    """Whether the development builds have the cache of dune, see rpmbuild.DUNE_CACHE."""
    again: bool = False
    """Whether the reused builds are made again too, rather than failing, like those xcraft reproduce compares."""
    width: int = 0
    """The least width of `tag`."""
    jobs: int = 1
    targets: list[str] = field(default_factory=list)
    with_deps: bool = True
    """Whether the plan has what the `targets` need, which _recorded_again() checks again at the end."""
    results: dict[str, Result] = field(default_factory=dict)
    stored: dict[str, bool] = field(default_factory=dict)
    """Whether the remote storage has the builds, by `<name>/<key>`."""
    prefetched: set[str] = field(default_factory=set, init=False)
    """The builds fetched at the start, by `<name>/<key>`, shown at their turn."""
    use_remote: bool = field(default=False, init=False)
    recorded: bytes = field(default=b"", init=False)
    """The state of the lock of the `keys`, see _lock_state()."""
    unrecorded: list[str] = field(default_factory=list, init=False)
    """The packages fetched, whose builds are recorded together, see _record_fetched()."""
    step: int = field(default=0, init=False)
    """The packages started so far, numbering their steps."""
    steps: int = field(default=0, init=False)
    """The packages to build, as known so far."""
    counted: dict[str, str] = field(default_factory=dict, init=False)
    """The keys of the packages to build, as known at the start."""
    linted: dict[str, bool] = field(default_factory=dict, init=False)
    lint_errors: set[str] = field(default_factory=set, init=False)
    """The development builds with errors of rpmlint, in their specs or their packages, which fail final builds."""
    """Whether rpmlint found errors in the specs."""
    board: Board | None = field(default=None, init=False)
    tag: int = field(default=0, init=False)
    """The width of the package names starting the lines of the builds."""
    expected: dict[str, float] = field(default_factory=dict, init=False)
    """The expected durations of the packages to build, which the board shows the progress of."""
    pending: list[str] = field(default_factory=list, init=False)
    """The packages not started yet, the one starting the longest chain of builds first."""
    running: dict[Future[None], _Started] = field(default_factory=dict, init=False)
    needs: dict[str, set[str]] = field(default_factory=dict, init=False)
    """The packages of the plan each one needs at the start, for _left()."""
    known: set[str] = field(default_factory=set, init=False)
    """The packages of the plan and those they need at the start, see _unplanned()."""
    requeued: set[str] = field(default_factory=set, init=False)
    """The packages put back in the queue once, to wait for packages of the plan."""
    failed_with: dict[str, str] = field(default_factory=dict, init=False)
    """The keys the packages failed with: a failure holds only while their key stays the same, see _holds()."""

    def _schedule(self, plan: list[str]) -> None:
        """Set expected durations, initial dependencies (`needs`) and all reachable packages (`known`). Order
        `pending` by the duration of the longest chain each package starts, longest first. In CI, show how many
        packages to build, which the board shows on a terminal.
        """
        durations = {n: previous_duration(self.project, n) or 0 for n in plan}
        self.expected = {n: durations[n] for n in self.counted}
        deps = self.project.planned_deps
        self.needs = {n: deps[n] & durations.keys() for n in plan}
        self.known = reachable(deps, plan)
        # Walk backwards in build order, passing the longest chain to each of its dependencies.
        priorities = dict.fromkeys(plan, 0.0)
        for name in reversed(plan):
            priorities[name] += durations[name] or 60
            for dep in self.needs[name]:
                priorities[dep] = max(priorities[dep], priorities[name])
        self.pending = sorted(plan, key=priorities.__getitem__, reverse=True)
        if in_ci() and (n := self.steps):
            messages.print(f"building {n} packages, {min(self.jobs, n)} at once" if n > 1 else "building 1 package")

    def build(self, plan: list[str]) -> list[Result]:
        """Build the packages of `plan`, `jobs` at once, and return how it went, see scheduler.build().

        A package starts once the packages of `plan` it needs are done, the one starting the longest chain first. Only
        the containers run in threads: the main thread does the rest, one package at a time, like recording in the lock.
        """
        project = self.project
        self.use_remote = self.fetch != "none" and bool(project.config.remote)
        self._ask_storage(plan)
        self.recorded = _lock_state(project)
        self.counted = {name: self.keys[name] for name in plan if self._to_build(name)}
        self.steps = len(self.counted)
        # those surely built, before their builds; the others at their turn, unless fetched
        self.tag = max([self.width, *map(len, plan)])  # before the lines of the linting of the specs
        self._lint_specs(
            [n for n in self.counted if not self._unlinted(n) and (n in self.autorev or not self.use_remote)]
        )
        self._schedule(plan)
        pending, running = self.pending, self.running
        with (
            ThreadPoolExecutor(self.jobs) as pool,
            board("Building", sum(self.expected.values()), self.jobs, left=self._left) as self.board,
        ):
            try:
                while pending or running:
                    while len(running) < self.jobs and (name := self._startable()):
                        pending.remove(name)
                        progress.write_queue(project, pending)
                        started = self._start(name)
                        if started is None:  # waiting for what it now needs
                            pending.append(name)
                        elif isinstance(started, Result):
                            self._done_with(started)
                        else:
                            running[pool.submit(self._run_build, started)] = started
                        self._summarize()
                    if running:
                        self._finish_some(pool)
            except BaseException:
                for started in running.values():
                    container.kill(build_container(project, started.name))
                wait(running)
                for started in running.values():
                    started.shown.close()
                    started.turn.close()
                raise
        self._refresh()
        return self._recorded_again()

    def _finish_some(self, pool: ThreadPoolExecutor) -> None:
        """Wait for running builds, at least one, and take their results, or start them again in `pool`."""
        for future in wait(self.running, return_when=FIRST_COMPLETED)[0]:
            finished = self._finish(self.running.pop(future), future)
            if isinstance(finished, Result):
                self._done_with(finished)
            else:
                self.running[pool.submit(self._run_build, finished)] = finished
            self._summarize()

    def _ask_storage(self, plan: list[str]) -> None:
        """Ask the remote storage at once for the builds of `plan` not cached, with the keys of the start: which it has
        with `fetch` needed, or else fetch them, but the development builds.
        """
        if not self.use_remote:
            return
        missing = [name for name in plan if not cached_build(self.project, name, self.keys[name]).exists()]
        if self.fetch == "needed":
            found = stored(self.project, missing, self.keys)
            self.stored = {f"{n}/{self.keys[n]}": available for n, available in found.items()}
        elif missing := [name for name in missing if name not in self.autorev and not self._cached(name)]:
            self.prefetched = _fetched_builds(self.project, missing, self.keys)

    def _startable(self) -> str | None:
        """Return the first pending package whose current dependencies in the plan are done, or None if waiting.
        If none is ready and nothing runs, take the first pending package so the scheduler can make progress.
        """
        for name in self.pending:
            if self.project.planned_deps[name] & self.needs.keys() <= self.results.keys():
                return name
        return self.pending[0] if self.pending and not self.running else None

    def _left(self) -> float:
        """Return the expected time left, running the pending builds `jobs` at once from their last durations. Called by
        the board, in its thread: on copies of what the main thread changes.
        """
        now, clock, done = time.monotonic(), 0.0, set(self.results)
        running: dict[str, float] = {
            s.name: max(self.expected.get(s.name, 0) - (now - s.start), 0) for s in list(self.running.values())
        }
        pending = list(self.pending)
        while pending or running:
            for name in [n for n in pending if self.needs[n] <= done][: self.jobs - len(running)]:
                pending.remove(name)
                running[name] = clock + self.expected.get(name, 0)
            if not running:  # what is pending waits for what nothing runs, as the builds would not
                break
            clock = min(running.values())
            done.update(n for n, end in running.items() if end == clock)
            running = {n: end for n, end in running.items() if end > clock}
        return clock

    def _done_with(self, result: Result) -> None:
        """Take the `result` of a package, and count its expected duration as done on the board, or out."""
        self.results[result.name] = result
        if self.board and (expected := self.expected.pop(result.name, 0)):
            if result.status == "built":
                self.board.done += expected
            else:
                self.board.total -= expected

    def _summarize(self) -> None:
        if self.board:
            counts = Counter(r.status for r in self.results.values())
            failed = counts["failed"] + counts["skipped"]
            self.board.summary = f"{self.step - len(self.running)}/{self.steps}" + (
                f", [red]{failed} failed[/]" if failed else ""
            )

    def _start(self, name: str) -> Result | _Started | None:
        """Return the result of `name` when it is not to build, or else start its build, see _finish(). Its key and
        dependencies are looked for again when what the builds fetched for its dependencies recorded changes them, like
        to the key of the build of the main branch it reuses, or to a package of ours one of them waits for, to fetch
        too. None, once, when it now needs packages of the plan not done yet.
        """
        project = self.project
        with ExitStack() as turn:
            turn.enter_context(progress.turn(project, name))
            while True:
                self._refresh()
                if result := self._done(name) or self._from_storage(name) or self._not_built(name):
                    result = self._lint_cached(result)
                    self._show_kept(result)
                    self.steps -= name in self.counted
                    return result
                if result := self._lint_failed(name):
                    self.steps -= name in self.counted
                    return result
                inputs = self._inputs(name)
                if self.use_remote:
                    with for_package(name, self.tag):
                        self._fetch_for(name)
                if result := self._unfetched(name):
                    self.steps -= name in self.counted
                    return result
                self._record_fetched()  # for its build root, with what the builds of its dependencies generated
                if self._inputs(name) == inputs:
                    break
            if unplanned := self._unplanned(name):
                console.print(f"[yellow]↻[/] {name}: it now needs {', '.join(unplanned)}, not planned: replanning")
                self.steps -= name in self.counted
                return Result(name, "again")
            if name not in self.requeued and (waited := self._waited(name)):
                log.debug("%s waits for %s, which it now needs", name, ", ".join(waited))
                self.requeued.add(name)
                return None
            self.step += 1
            self.steps = max(self.steps, self.step)  # or more than counted, when the keys changed
            if isinstance(launched := self._launch(name), _Started):
                launched.turn = turn.pop_all()
            return launched

    def _inputs(self, name: str) -> tuple[str, set[str]]:
        """Return the key of `name`, and the packages it needs, with those their builds wait for."""
        deps = self.project.planned_deps
        return self.keys[name], reachable(deps, deps[name])

    def _waited(self, name: str) -> list[str]:
        """Return the packages of the plan `name` now needs, not done yet, as what was fetched recorded more."""
        deps = self.project.planned_deps
        return sorted(reachable(deps, deps[name]) & self.needs.keys() - self.results.keys() - {name})

    def _unplanned(self, name: str) -> list[str]:
        """Return the packages of ours to build that `name` now needs, and did not need at the start."""
        deps = self.project.planned_deps
        return sorted(d for d in reachable(deps, deps[name]) - self.known if self._to_build(d))

    def _show_kept(self, result: Result) -> None:
        """Show that `result` keeps the build of the main branch, as packages it is built against reuse theirs."""
        project, name = self.project, result.name
        if result.failed or self.counted.get(name) in (None, self.keys[name]) or not (fork := buildid.base(project)):
            return
        needed = reachable(project.deps, project.deps[name])
        reused = sorted(n for n in needed if n in self.results and self.results[n].status == "reused")
        if reused and (i := fork.ids.get(name)) and self.keys[name] == f"{i.key}+b{i.build}":
            console.print(f"[green]=[/] {name} [green]keeps its build +b{i.build}[/]")
            log.debug("%s not built, as %s reused", name, ", ".join(reused))

    def _failed(self, name: str, error: Exception, key: str | None = None) -> Result:
        """Show why `name` failed, and return its failure, with its current key, or `key` it was built with."""
        _show_failure(self.project, name, error, verbose=self.verbose, tag=self.tag)
        self.failed_with[name] = key or self.keys[name]
        return Result(name, "failed")

    def _launch(self, name: str) -> Result | _Started:
        project = self.project
        built_image(project)  # only when a package is to build, rather than cached, fetched or stored: failing all
        start = time.monotonic()
        try:
            pinned.repository(project)  # here, for the build: checking it runs a container of its own, once
            if error := project.packages[name].error:
                raise BuildError(error)
            compared = self._to_compare(name)
            with for_package(name, self.tag):
                replace = root_replacements(resolved_root(project, name), name)
                tree = prepare_tree(project, name, self.hashes[name])
                repo = deps_repo(project, name, self.keys)
                repo.index()  # here: indexing runs a container of its own
        except (OSError, RuntimeError, ValueError) as e:
            return self._failed(name, e)
        shown = ExitStack()
        step = f"{self.step}/{self.steps}"
        on_line = shown.enter_context(_shown(project, name, self.tag, step, whole=self.verbose))
        key = self.keys[name]
        return _Started(
            name, tree, repo, replace, key, release_suffix(compared or key), compared, start, on_line, shown
        )

    def _run_build(self, started: _Started) -> None:
        project, name = self.project, started.name
        run_build(
            project,
            name,
            started.repo,
            "a",
            replace=started.replace,
            suffix=started.suffix,
            nocheck=self._nocheck(name),
            fast=name in self.autorev,
            cached_dune=self.dune_cache and name in self.autorev,
            log=project.log(name),
            on_line=started.on_line,
        )

    def _lint_specs(self, names: list[str]) -> None:
        """Lint the specs of `names`, but those that cannot be parsed, which fail to build."""
        project = self.project
        if not (names := [n for n in names if n not in self.linted and not project.packages[n].error]):
            return
        specs = {n: [lint.spec(project, n)] for n in names}
        if len(names) > 1:
            self.linted |= lint.findings(project, specs, show="linting the specs", width=self.tag)
            return
        with for_package(names[0], self.tag):
            self.linted |= lint.findings(project, specs, show=f"linting the spec of {names[0]}", width=self.tag)

    def _unlinted(self, name: str) -> bool:
        """Return whether `name` is a development build that rpmlint does not lint, see Lint."""
        return name in self.autorev and self.lint == "off"

    def _lint_failed(self, name: str) -> Result | None:
        """Return the failure of `name` when rpmlint found errors in its spec: a development build only shows them,
        and notes them in `lint_errors`, see Lint.
        """
        if self._unlinted(name):
            return None
        self._lint_specs([name])
        if not self.linted.get(name):
            return None
        if name in self.autorev and self.lint == "warn":
            self.lint_errors.add(name)
            return None
        return self._failed(name, BuildError("rpmlint found errors in its spec"))

    def _lint_cached(self, result: Result) -> Result:
        """Return `result`, or the failure of its cached development build on the errors of rpmlint, in its spec or its
        packages, when it fails on them, see Lint: a development build is cached even with errors.
        """
        name = result.name
        if result.status != "cached" or name not in self.autorev or self.lint != "fail":
            return result
        files = {
            name: [
                lint.spec(self.project, name),
                *lint.binaries(cached_build(self.project, name, self.keys[name]) / "RPMS"),
            ]
        }
        if lint.findings(self.project, files, show=f"linting the cached build of {name}", width=self.tag)[name]:
            return self._failed(name, BuildError("rpmlint found errors in its spec or its packages"))
        return result

    def _lint_binaries(self, name: str, tree: Path) -> None:
        """Lint the binary packages of `name` in `tree`: raise for the errors of a final build, not to cache it, or of a
        development build failing on them; note those of the other development builds in `lint_errors`, see Lint.
        """
        if self._unlinted(name):
            return
        files = {name: lint.binaries(tree / "RPMS")}
        if not lint.findings(self.project, files, show=f"linting the packages of {name}", width=self.tag)[name]:
            return
        if name in self.autorev and self.lint == "warn":
            self.lint_errors.add(name)
            return
        msg = "rpmlint found errors in its packages"
        raise BuildError(msg)

    def _nocheck(self, name: str) -> bool:
        return self.nocheck and name in self.autorev

    def _refresh(self) -> None:
        """Compute the `keys` and `autorev` again, from the `hashes`, when the builds changed the lock."""
        if (state := _lock_state(self.project)) != self.recorded:
            resolution.prepare(self.project)
            (self.keys, self.autorev), self.recorded = dev_keys(self.project, self.dev, self.hashes), state

    def _done(self, name: str) -> Result | None:
        """Return the result of `name` when it is not to build: failed, as it or a dependency changed since the start,
        fetched at the start, or cached.
        """
        project = self.project
        if edited := [
            n for n in sorted(reachable(project.deps, [name])) if buildkey.directory(project, n) != self.hashes[n]
        ]:
            return self._failed(
                name, BuildError(f"{', '.join(edited)} changed since the builds started, so they must be built again")
            )
        if f"{name}/{self.keys[name]}" in self.prefetched:
            return self._fetched(name)
        return Result(name, "cached") if self._cached(name) else None  # nothing to show: only the counts

    def _to_build(self, name: str) -> bool:
        return not self._cached(name) and not self.stored.get(f"{name}/{self.keys[name]}", False)

    def _cached(self, name: str) -> bool:
        """Return whether `name` has a usable cached build: with the tests of its spec, unless --nocheck."""
        remove_unusable_builds(self.project, name, self.keys[name])  # its key may have changed since the start
        if not cached_build(self.project, name, self.keys[name]).exists():
            return False
        return self._nocheck(name) or not unchecked(self.project, name, self.keys[name])

    def _from_storage(self, name: str) -> Result | None:
        """Return the result of `name` when the remote storage has its build: fetched, or noted with `fetch` needed."""
        if not self.use_remote or name in self.autorev:
            return None
        try:
            if self.fetch != "needed":
                return self._fetched(name) if fetch_build(self.project, name, self.keys[name]) else None
            # fetched by _fetch_for(), if a build needs it
            if (build := f"{name}/{self.keys[name]}") not in self.stored:
                self.stored[build] = _stored_build(self.project, name, self.keys[name])
            return Result(name, "stored") if self.stored[build] else None
        except remote.RemoteError as e:
            warn(f"the remote storage is unavailable, so no more builds are fetched from it: {escape(str(e))}")
            self.use_remote = False
            return None

    def _reused(self, name: str) -> str | None:
        """Return how `name` takes a build of the main branch with its current key, reused or restored, or None."""
        i = buildid.read(self.project).get(name)
        if not i or self.keys[name] != f"{i.key}+b{i.build}":
            return None
        return "restores" if i.restored_from else "reuses" if i.accepts else None

    def _not_built(self, name: str) -> Result | None:
        """Return the failure of `name` when it is not to build: skipped after failed dependencies, failed without
        `build_missing`, or when it reuses the build of the main branch, unless `again`, or restores one, never rebuilt
        under its number.
        """
        deps = self.project.planned_deps[name]
        if failed := sorted(dep for dep in deps if dep in self.results and self.results[dep].failed):
            console.print(
                f"[yellow]-[/] {name} [yellow]skipped[/]: required builds did not complete: {', '.join(failed)}"
            )
            return Result(name, "skipped")
        taken = self._reused(name)
        if self.build_missing and (not taken or (self.again and taken == "reuses")):
            return None
        arch, main = self.project.arch, self.project.config.main_branch
        found = f"no build for {arch} in the remote storage" if self.use_remote else f"not built for {arch}"
        why = (
            f"It {taken} a build of {main}, which is never rebuilt."
            + (" Restore another build, or none, see xcraft reuse --check." if taken == "restores" else "")
            if self.build_missing
            else "This command does not build."
        )
        unused = "" if self.use_remote else ", and the remote storage is not used"
        return self._failed(name, BuildError(f"{found}{unused}. {why}"))

    def _fetch_for(self, name: str) -> None:
        """Fetch what the build of `name` needs from the remote storage: the compiler cache, and the builds of its
        dependencies only there, see Fetch.
        """
        project, deps = self.project, self.project.planned_deps
        ccache.fetch_missing(project, name)
        try:
            for dep in sorted(reachable(deps, deps[name])):
                key = self.keys[dep]
                if not cached_build(project, dep, key).exists() and fetch_build(project, dep, key):
                    self.results[dep] = self._fetched(dep)
        except remote.RemoteError as e:
            warn(
                "the remote storage is unavailable, so the builds of the remaining dependencies aren't fetched: "
                f"{escape(str(e))}"
            )

    def _unfetched(self, name: str) -> Result | None:
        project, deps = self.project, self.project.planned_deps
        if missing := [
            dep
            for dep in sorted(reachable(deps, deps[name]))
            if dep in self.results
            and self.results[dep].status == "stored"
            and not cached_build(project, dep, self.keys[dep]).exists()
        ]:
            return self._failed(
                name, BuildError(f"required builds not fetched from the remote storage: {', '.join(missing)}")
            )
        return None

    def _fetched(self, name: str) -> Result:
        """Show the build of `name` just fetched, and return its result: recorded later, see _record_fetched()."""
        self.unrecorded.append(name)
        console.print(f"[green]↓[/] {name} [green]fetched[/]")
        return Result(name, "fetched")

    def _waiting_for(self, names: list[str]) -> list[str]:
        """Return the packages whose binary packages miss what those of `names` provide, see Project.waits: recorded
        again before the builds installing them.
        """
        project = self.project
        provided = {c for c, ps in providers(project.packages).items() if ps & {*names}}
        owners = {b.name: n for n, package in project.parsed.items() for b in package.binaries}
        return sorted({owners[b] for b, missing in project.waits.items() if b in owners and provided & {*missing}})

    def _record_fetched(self) -> None:
        """Record what rpm generated for the builds fetched since the last time, together, before a build that may need
        them: once, rather than after each fetch with only some of our builds there, which what they generated may
        resolve to. The packages waiting for them are recorded again, see _waiting_for().
        """
        if self.unrecorded:
            names = [*self.unrecorded, *self._waiting_for(self.unrecorded)]
            record_rpm_deps(self.project, names, self.keys, quiet=True)
            self.unrecorded.clear()
            self._refresh()

    def _finish(self, started: _Started, future: Future[None]) -> Result | _Started:
        """Return the result of the build of `started`, done in `future`, once checked and cached, and show it, or its
        next build when this one, only made to be compared to the main branch's, is not the same.

        Its dynamic BuildRequires are recorded in the lock, even when it fails. It is not cached when its package
        directory changed during the build, when its build root is not the one resolved for it, or when it did not make
        the packages of its spec, see xcraft.builds.checks. It is to build again when it found what changes its build
        root or its build number.
        """
        project, name, tree = self.project, started.name, started.tree
        started.shown.close()
        try:
            try:
                future.result()
            except ContainerError as e:
                # those it asked for before failing, maybe for one of ours not among its dependencies
                if (tree / "buildrequires.txt").exists() and record_dynamic(project, name, tree):
                    msg = f"{e}. Its dynamic BuildRequires changed, so it is built again once they are built."
                    raise BuildRootChangedError(msg) from None
                raise
            with for_package(name, self.tag):
                ccache.note_build(project, name, started.wall_start)
                keys = self._checked(name, tree, started.key, started.suffix)
                if started.compared:
                    if not (reproduced := self._compared(name, started.compared, tree)):
                        return self._built_again(started)
                else:
                    self._lint_binaries(name, tree)
                    self._cache(name, keys[name], tree)
                # with those waiting for it, see _waiting_for(), and _recorded_again()
                if record_rpm_deps(
                    project, [name, *self._waiting_for([name])], self.keys if started.compared else keys, quiet=True
                ):
                    self._refresh()  # locking what it needs before the next build is checked, which resolves
                if not started.compared:
                    keep_built(project, self.dev, self.autorev, [name], self.hashes)
                    reproduced = self._reproduced(name, keys[name])
        except BuildRootChangedError as e:
            console.print(f"[yellow]↻[/] {name}: {escape(str(e))}")
            return Result(name, "again")
        except (OSError, RuntimeError, ValueError) as e:  # ValueError: like invalid JSON the build wrote
            return self._failed(name, e, started.key)
        finally:
            started.turn.close()
        took = duration(time.monotonic() - started.start)
        if reproduced:
            console.print(
                f"[bold green]✓[/] {name} [green]rebuild matched {reproduced}[/], reusing {reproduced}, in {took}"
            )
            return Result(name, "reused")
        console.print(f"[bold green]✓[/] {name} [green]built[/] in {took}")
        return Result(name, "built")

    def _to_compare(self, name: str) -> str | None:
        """Return the key of the build of the main branch that `name` is first built with the number of, when its files
        have its release, see release_in_files in xcraft.toml: only then can it be the same, and reused. None when it
        cannot be reused, like when its directory changed, or when it was not the same already for the same inputs.
        """
        if name not in self.project.config.release_in_files or not (forked := self._forked(name, self.keys[name])):
            return None
        noted = self._differing(name)
        return None if noted.exists() and noted.read_text() == self._comparison(name, forked) else forked

    def _differing(self, name: str) -> Path:
        """Return the file noting the last comparison of `name` with a difference, see _to_compare()."""
        return self.project.state / "differing" / self.project.arch / name

    def _comparison(self, name: str, forked: str) -> str:
        return f"{self.keys[name].removesuffix(release_suffix(self.keys[name]))} {forked}\n"

    def _compared(self, name: str, forked: str, tree: Path) -> str | None:
        """Return the release suffix of the build of the main branch of the key `forked`, when the build of `name` in
        `tree`, made with its number, is the same, and now reuses it, or None, noting the difference.
        """
        project, suffix = self.project, release_suffix(forked)
        self._refresh()  # with what the build recorded
        with project.tmp_dir("compared") as built:
            for output in ("RPMS", "SRPMS"):
                (tree / output).rename(built / output)
            found = checks.compare(project, name, (built, suffix), (cached_build(project, name, forked), suffix))
        if found:
            log.debug("%s: not the same as its build %s: %s", name, suffix, found[0])
            (noted := self._differing(name)).parent.mkdir(parents=True, exist_ok=True)
            write_atomically(noted, self._comparison(name, forked))
        if found or not self._accepted(name, self.keys[name], forked):
            return None
        remove_tree(project, name)
        self._reuse()
        return suffix

    def _built_again(self, started: _Started) -> Result | _Started:
        """Start the build of `started` again, with its own build number, as it does not reuse the one compared."""
        name = started.name
        console.print(
            f"[yellow]↻[/] {name}: it doesn't reuse its build {started.suffix}, so it's built again as "
            f"{release_suffix(self.keys[name])}"
        )
        self.step += 1
        self.steps += 1
        if isinstance(launched := self._launch(name), _Started):
            launched.turn = started.turn.pop_all()
        return launched

    def _forked(self, name: str, built: str) -> str | None:
        """Return the key of the build of the main branch that the build of `name` may reuse, see _reproduced(), when it
        is cached or fetched, and is not `built`, the key of the new build. None when the build IDs cannot accept it:
        with --locked, after a build without the tests of its spec, which the build IDs would skip for good, or when a
        package it is built against is linked to a source tree, as the build IDs are those of the packages as committed.
        """
        project = self.project
        if (
            project.frozen
            or not self.reuse
            or self._nocheck(name)
            or not (fork := buildid.base(project))
            or not (forked := fork.ids.get(name))
        ):
            return None
        if (key := f"{forked.key}+b{forked.build}") == built:
            return None
        if links.links(project).keys() & {name, *reachable(project.deps, project.deps[name])}:
            return None
        if not (point := branches.fork_point(project)) or buildid.directory_changed(project, name, point.commit):
            return None
        try:
            if usable_build(project, name, key) or (self.use_remote and fetch_build(project, name, key)):
                return key
        except remote.RemoteError as e:
            warn(
                "the remote storage is unavailable, so the build of the main branch isn't fetched to be reused: "
                f"{escape(str(e))}"
            )
        return None

    def _accepted(self, name: str, key: str, forked: str) -> bool:
        """Return whether the build of `name` with `key`, the same as the main branch's `forked`, is accepted and now
        reuses it: the build IDs are written only when they accept the key of the inputs it was built from, which may
        have changed since.
        """
        project = self.project
        # with the lock as it is now, and what this build recorded: not when it changed since its build, like a pin
        self._refresh()
        if self.keys[name] != key:
            log.debug("%s: not reused, the lock changed since its build", name)
            return False
        # the package directories of the start of the run, whatever changed since; without the source trees, as the
        # build IDs, of the packages linked to one, but those of this build, see _forked()
        linked = {n: hash_dir(project.package_dirs[n], project.root) for n in links.links(project)}
        hashes = self.hashes | linked
        # the build key of the inputs compared: the build IDs giving its cache key, with the main branch as it is now
        ids = buildid.compute(project, buildid.base(project), hashes)
        accepted = ids[name].key if cache_keys(project, self.autorev, self.hashes, ids=ids)[name] == key else None
        if not (proposed := buildid.reproduced(project, name, hashes))[name].accepts:
            return False
        if (
            not accepted
            or proposed[name].accepts != accepted
            or f"{proposed[name].key}+b{proposed[name].build}" != forked
            or _lock_state(project) != self.recorded
        ):
            log.debug("%s: not reused, the lock or the main branch changed while it was compared", name)
            return False
        before = buildid.read(project)
        changed = buildid.update(project, ids=proposed)
        for n in changed:
            if n in proposed and n in before and before[n].accepts and not proposed[n].same(before[n]):
                console.print(f"{n}: stops reusing +b{before[n].build}, as {name} now reuses its earlier build")
        return name in changed

    def _reproduced(self, name: str, key: str) -> str | None:
        """Return the release suffix of the build of the main branch that the new build of `name` with `key` made again,
        when it now reuses it, as xcraft reuse would: the new build is dropped, and the keys of the packages built
        against it follow. A reuse of one of them ends with the key it accepted: the reused build has another release
        than the new one, which it was accepted with.
        """
        project = self.project
        if not (forked := self._forked(name, key)):
            return None
        try:
            found = checks.differences(project, name, key, forked)
        except (OSError, RuntimeError, ValueError) as e:  # built all the same, only not reused
            warn(
                f"{name}: its build {release_suffix(forked)} can't be compared to the new one, so it isn't reused: "
                f"{escape(str(e))}"
            )
            return None
        if found:
            log.debug("%s: not the same as its build %s: %s", name, release_suffix(forked), found[0])
            return None
        if not self._accepted(name, key, forked):
            return None
        shutil.rmtree(cached_build(project, name, key))
        self._reuse()
        return release_suffix(forked)

    def _reuse(self) -> None:
        """Compute the `keys` and `autorev` again, once the build IDs reuse a build."""
        self.keys, self.autorev = dev_keys(self.project, self.dev, self.hashes)
        self.recorded = _lock_state(self.project)

    def _checked(self, name: str, tree: Path, key: str, suffix: str) -> dict[str, str]:
        """Check the build of `name` in `tree` for `key`, made with the release `suffix`, and return the keys, with what
        it recorded. It is to build again when its key changed during the build, like when a package it is built against
        reused a build.
        """
        project, keys = self.project, self.keys
        if keys[name] != key:
            msg = (
                "its dependencies changed during its build, like one reusing an earlier build, so it is rebuilt with "
                "its new key"
            )
            raise BuildRootChangedError(msg)
        if record_build(project, name, tree, suffix=suffix):
            keys = cache_keys(project, self.autorev, self.hashes)  # covering what the build recorded
            if release_suffix(keys[name]) != release_suffix(key):
                msg = "its dynamic BuildRequires changed its build number, so it is built again"
                raise BuildRootChangedError(msg)
        if buildkey.directory(project, name) != self.hashes[name]:  # those of its key, staged
            msg = (
                f"{project.package_dirs[name].relative_to(project.root)} changed during the build, so it must be built "
                "again"
            )
            raise BuildError(msg)
        return keys

    def _cache(self, name: str, key: str, tree: Path) -> None:
        """Move the build of `name` in `tree` to the cache with its `key`, signed by the key of the command once
        rpmbuild is gone: the specs never get near the key.
        """
        project, signer = self.project, run_signer(self.project)
        sign_rpms(signer, project, tree / "RPMS", tree / "SRPMS")
        build_dir = signed_build_dir(project, signer.key, name, key)
        # assembled next to it, and renamed, not to leave a partial build in the cache
        new = build_dir.with_name(f".{build_dir.name}")
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir(parents=True)
        for output in ("RPMS", "SRPMS"):
            (tree / output).rename(new / output)
        (new / KEY_FILE).write_text(signer.public_key())
        write_build_repodata(project, new)
        write_build_manifest(project, name, key, new, signer)
        if name in self.autorev:
            # the suffixes of all the development builds of the run, its own and those of the dependencies built with it
            (new / "autorev").write_text(json.dumps(self.autorev, sort_keys=True))
        if self._nocheck(name):
            (new / NOCHECK).touch()
        shutil.copy2(project.log(name), new / "build.log")
        if (build_dir / NOCHECK).exists() and not (new / NOCHECK).exists():
            shutil.rmtree(build_dir)  # replaced by the build with the tests of its spec
        if build_dir.exists():  # an earlier build of the same inputs
            shutil.rmtree(new)
        else:
            new.rename(build_dir)
        remove_tree(project, name)

    def _recorded_again(self) -> list[Result]:
        """Record what rpm generated for the cached builds again, and return the results: the packages built or fetched
        may provide what was unresolved before, so those built against them are built or fetched again. So are the
        packages the plan now needs without a result, and those that failed with other inputs, see _holds().
        """
        self.unrecorded.clear()  # recorded with all the others
        cached = [n for n, k in self.keys.items() if cached_build(self.project, n, k).exists()]
        if record_rpm_deps(self.project, cached, self.keys):
            self._refresh()
        # first, to fail on a dependency cycle found during the builds, rather than follow it below
        plan = build_order(self.project.planned_deps, self.targets, with_deps=self.with_deps) if self.targets else []
        held: dict[str, bool] = {}

        def holds(name: str) -> bool:
            if name not in held:
                held[name] = False  # while it is checked: a skip in a cycle does not hold
                held[name] = self._holds(self.results[name], holds)
            return held[name]

        results = [r if holds(r.name) else Result(r.name, "again") for r in self.results.values()]
        if missing := [n for n in plan if n not in self.results]:
            console.print(f"[yellow]↻[/] {', '.join(missing)}: now needed by the packages of the plan")
        return results + [Result(n, "again") for n in missing]

    def _holds(self, result: Result, holds: Callable[[str], bool]) -> bool:
        """Return whether `result` still holds with the current keys: its build is cached, or stored; its failure was
        with the same key; it was skipped after a failure of a dependency that `holds`.
        """
        name, key = result.name, self.keys[result.name]
        match result.status:
            case "stored":
                return bool(self.stored.get(f"{name}/{key}"))
            case "failed":
                if self.failed_with.get(name, key) == key:
                    return True
                console.print(f"[yellow]↻[/] {name}: its inputs changed since it failed")
                return False
            case "skipped":
                deps = self.project.planned_deps.get(name, set())
                return any(self.results[d].failed and holds(d) for d in sorted(deps) if d in self.results)
            case "again":
                return False
        return cached_build(self.project, name, key).exists()


REPLANS = 10
"""The plans a build makes at most, each one finding more of the dependencies the builds discover."""


def build(
    project: Project,
    targets: list[str],
    *,
    with_deps: bool = True,
    verbose: bool = False,
    dev: str | None = None,
    nocheck: bool = False,
    fetch: Fetch = "all",
    build_missing: bool = True,
    lint: Lint = "warn",
    reuse: bool = True,
    dune_cache: bool = False,
    again: bool = False,
    width: int = 0,
    jobs: int | None = None,
) -> tuple[list[Result], dict[str, str], dict[str, str]]:
    """Build targets against a prepared lock. Return results, all cache keys and development suffixes.

    Build IDs are updated or checked before and after the run. New dependencies trigger a replan, as long as each one
    finds more of them, up to REPLANS; edits to a package or its dependencies during the run fail that build. See
    Fetch for download policies. Without `build_missing`, a cache and storage miss fails instead of starting a build.

    Final builds can be published, so they always run %check and fail on lint errors. Development builds may skip
    %check, and only report lint errors, or skip the lint, or fail on its errors, see Lint: a warning names their
    packages with errors at the end. The Dune cache precludes identical rebuilds. `again` rebuilds even reused packages
    for comparison by xcraft reproduce.
    """
    if dev is None:
        links.check_none(project, "final builds")
    update_build_ids(project)
    hashes = buildkey.directories(project)  # of the start, edits made since failing the builds, see _Run._done()
    seen = set[tuple[bytes, frozenset[str]]]()
    lint_errors = set[str]()
    for _ in range(REPLANS):
        keys, autorev = _record_cached(project, dev, hashes)
        plan = build_order(project.planned_deps, targets, with_deps=with_deps)
        run = _Run(
            project,
            hashes,
            keys,
            autorev,
            dev=dev,
            nocheck=nocheck,
            verbose=verbose,
            fetch=fetch,
            build_missing=build_missing,
            lint=lint,
            reuse=reuse,
            dune_cache=dune_cache,
            again=again,
            width=width,
            jobs=jobs or _default_jobs(),
            targets=targets,
            with_deps=with_deps,
        )
        with progress.queue(project):
            results = run.build(plan)
        keys, autorev = run.keys, run.autorev
        lint_errors |= run.lint_errors
        # another plan only while the last one found more: the lock, or what is to build again, changed
        redo = frozenset(r.name for r in results if r.status == "again")
        if not redo or (state := (_lock_state(project), redo)) in seen:
            break
        seen.add(state)
        console.print("build inputs changed during this run; replanning the remaining builds")
    update_build_ids(project)  # with what the builds found
    _warn_waiting(project, [r.name for r in results], keys, dev)
    if lint_errors:
        names = sorted(lint_errors)
        warn(f"rpmlint found errors in {', '.join(names)}, which fail their final builds, like those of CI")
        hint("see them with ", f"xcraft lint {' '.join(names)}", ", or fail on them with --lint")
    # those to build again still, after the last plan
    return [Result(r.name, "failed") if r.status == "again" else r for r in results], keys, autorev
