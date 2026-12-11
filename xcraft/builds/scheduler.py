"""Building packages in the build environment, with a cache of the results (see xcraft.builds.cache).

The builds run against a local repository holding the cached results matching
the current keys, with a priority taking over the build environment's
repositories. Packages not built locally come from those repositories.
"""

from __future__ import annotations

import json
import os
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
from xcraft.buildenv.graph import build_order, dependents, providers, reachable
from xcraft.buildenv.lock import lock_path
from xcraft.buildenv.rpmsign import sign_rpms
from xcraft.builds import buildid, buildkey, ccache, checks, lint, progress
from xcraft.builds.cache import (
    BUILT_FROM,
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
    untested,
    usable_build,
    write_build_manifest,
)
from xcraft.builds.checks import BuildRootChangedError, record_build, record_dynamic, record_rpm_deps, resolved_root
from xcraft.builds.devbuilds import dev_keys, keep_built
from xcraft.builds.rpmbuild import build_container, prepare_tree, remove_tree, root_replacements, run_build
from xcraft.display import (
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
from xcraft.signing import KEY_FILE, run_signer
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from xcraft.buildenv.buildlock import BuildId
    from xcraft.buildenv.localrepo import LocalRepo
    from xcraft.project import Project

Status = Literal["cached", "stored", "fetched", "built", "reused", "failed", "skipped", "again"]
"""What became of a package in a build: stored, in the remote storage only, see Fetch; again, to build again."""
Fetch = Literal["all", "needed", "none"]
"""What the builds fetch from the remote storage rather than build: all they can, or the builds of the dependencies
of those to build only, or nothing."""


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
    """The packages of builds, in their order, those to build, those only in the remote storage, and those of them to
    fetch.
    """

    order: list[str]
    to_build: list[str]
    stored: set[str]
    fetched: set[str]


@contextmanager
def _shown(project: Project, name: str, tag: int, *, whole: bool = False) -> Generator[Callable[[str], None]]:
    """Show the build log of `name`, given line by line to the function yielded: whole with `whole`, or only its errors
    and warnings, while it runs, on a line of the board of the builds on a terminal, and in CI when it starts and every
    minute. The lines shown follow the name of the package, padded to `tag`, like those of the other builds.
    """
    if whole:
        yield tagged(name, tag, console)
        return
    if in_ci():  # its start, which its activity does not show there, after the name of the package
        tagged(name, tag)("building")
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
    """Download the build of `name` with `key` from the remote storage into the cache, signed by the first key of
    build_signers() it has, and return whether it has one: shown by `transfer`, see display.transfers(), or else by
    `on_line`, or else by an activity of its own.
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
    """Return the size of the build of `name` with `key` in the remote storage, signed by the first key of
    build_signers() it has, from its manifest, or None when it has none.
    """
    return next(
        (
            size
            for f in build_signers(project)
            if (size := trees.tree_size(project, build_path(project, name, key, f), f)) is not None
        ),
        None,
    )


def _fetched_builds(project: Project, names: list[str], keys: dict[str, str]) -> set[str]:
    """Download the builds of `names` with `keys` from the remote storage into the cache, concurrently, and return
    those it had, by `<name>/<key>`: not those it failed to download, asked again one by one then.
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
    """Return whether the remote storage has the build of `name` with `key`, signed by a key of build_signers()."""
    return any(trees.tree_available(project, build_path(project, name, key, f), f) for f in build_signers(project))


def _hint_ended_reuses(project: Project, before: dict[str, BuildId], ids: dict[str, BuildId]) -> None:
    """Hint at keeping the builds of the main branch that it reused by a choice of the maintainer, which the build IDs
    `before` still reused, and `ids` no longer do, though the package directories did not change: like after a change
    of a package they are built against, or the merge conflicts of xcraft.builds.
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
    """Warn of the packages of `names` whose changelog changed since the main branch, but not their
    epoch-version-release, in `ids`: like a bump of the branch which the main branch made too meanwhile, after a
    rebase. Their builds would have the release of the main branch's, for other changes.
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
    """Update the build IDs of the packages, showing the changed ones, and return them, or fail with --locked, see
    xcraft.builds.buildid, and the packages of the merge conflicts of xcraft.builds it numbered again. Hint at keeping
    the builds of the main branch it reused, when they stop being reused.
    """
    before, conflicted = buildid.read(project), sorted(project.conflicted)
    if changed := buildid.update(project):
        ids = buildid.read(project)
        shown = (f"{name} +b{ids[name].build}" if name in ids else f"{name} removed" for name in changed)
        console.print(f"updated the build IDs: {', '.join(shown)}")
        if conflicted:
            console.print(f"resolved the merge conflicts of xcraft.builds: {', '.join(conflicted)} numbered again")
            project.conflicted.clear()
        _hint_ended_reuses(project, before, ids)
        _warn_unbumped(project, changed, ids)
    return changed


def _record_cached(project: Project, dev: str | None, hashes: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Return the keys of the package directories of `hashes`, and the suffixes of the development builds `dev`, with
    what rpm generated for the cached builds of these keys recorded first: restored from what they kept, without
    resolving it again but for those without it, which the builds do after them, see _recorded_again().
    """
    for _ in range(5):
        keys, autorev = dev_keys(project, dev, hashes)
        if not record_rpm_deps(
            project,
            [n for n, k in keys.items() if usable_build(project, n, k)],
            keys,
            quiet=True,
            loose=True,
        ):
            return keys, autorev
        resolution.prepare(project)  # for what they recorded
    msg = "the build keys keep changing with what the cached builds recorded. Run again."
    raise BuildError(msg)


def planned(
    project: Project,
    targets: list[str],
    *,
    with_deps: bool = True,
    dev: str | None = None,
    nocheck: bool = False,
    fetch: Fetch = "all",
) -> Plan:
    """Return the plan of the builds of `targets` and, unless `with_deps` is false, what they need, see build(), with
    what rpm generated for the cached builds recorded first: those cached without the tests of their specs are built
    again, but the development builds with `nocheck`.
    """
    if dev is None:
        links.check_none(project, "final builds")
    keys, autorev = _record_cached(project, dev, buildkey.directories(project))
    order = build_order(project.planned_deps, targets, with_deps=with_deps)
    to_build = [
        n
        for n in order
        if not usable_build(project, n, keys[n]) or (untested(project, n, keys[n]) and not (nocheck and n in autorev))
    ]
    stored = set()
    if fetch != "none" and project.config.remote:
        # the development builds are made, never fetched, as by build()
        names = [n for n in to_build if n not in autorev]
        try:
            with thread_pool(remote.REQUESTS) as pool:
                found = pool.map(lambda name: _stored_build(project, name, keys[name]), names)
                stored = {name for name, has in zip(names, found, strict=True) if has}
        except remote.RemoteError as e:
            warn(
                "the builds of the remote storage can't be checked, so the missing builds are planned as local "
                f"builds: {escape(str(e))}"
            )
        to_build = [name for name in to_build if name not in stored]
    needed = reachable(project.planned_deps, {d for n in to_build for d in project.planned_deps[n]})
    return Plan(order, to_build, stored, stored if fetch == "all" else stored & needed)


def stored(project: Project, names: list[str], keys: dict[str, str]) -> dict[str, bool]:
    """Return whether the remote storage has the builds of `names` with `keys`, by `<name>/<key>`, asked
    concurrently: nothing when it cannot be asked, as each one is asked again then.
    """
    try:
        with thread_pool(remote.REQUESTS) as pool:
            found = pool.map(lambda name: _stored_build(project, name, keys[name]), names)
            return {f"{name}/{keys[name]}": stored for name, stored in zip(names, found, strict=True)}
    except remote.RemoteError:
        return {}


def hint_unbuilt_dependents(project: Project, names: list[str], dev: str | None) -> None:
    """Hint at building the packages built against `names`, which xcraft repo, iso and boot given packages do not
    build: those whose builds of the development builds `dev` are neither cached nor in the remote storage. The full
    build makes them, and reuses the builds of the main branch the same.
    """
    if not names or not (built_against := dependents(project.deps, names) - set(names)):  # deps prepare the project
        return
    keys = dev_keys(project, dev, buildkey.directories(project))[0]
    unbuilt = [n for n in sorted(built_against) if not cached_build(project, n, keys[n]).exists()]
    if (final := [n for n in unbuilt if not is_dev_build(keys[n])]) and project.config.remote:
        found = stored(project, final, keys)
        unbuilt = [n for n in unbuilt if not found.get(f"{n}/{keys[n]}")]
    if unbuilt:
        hint(
            f"{', '.join(unbuilt)} {'is' if len(unbuilt) == 1 else 'are'} built against {', '.join(sorted(names))} "
            "and not rebuilt: ",
            "xcraft build",
            " before committing",
        )


def missing_builds(project: Project, names: list[str]) -> dict[str, list[str]]:
    """Return the architectures of the project whose builds of `names` are neither cached nor in the remote storage, by
    name: a reused build is never made again, and fails to build there, as the main branch never had it. Not those
    whose specs exclude an architecture.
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
            if not found.get(f"{name}/{keys[name]}"):
                missing.setdefault(name, []).append(platform.arch)
    return missing


def _lock_state(project: Project) -> bytes:
    """Return the content of the lock, and what the builds recorded, which the keys depend on."""
    records = load_builds(project).model_dump_json(exclude={"ids"}).encode()
    return (path.read_bytes() if (path := lock_path(project)).exists() else b"") + records


def _show_failure(project: Project, name: str, error: Exception, *, verbose: bool, tag: int) -> None:
    """Show why the build of `name` failed, with the end of its log when it failed in the build environment, after
    the whole log in CI, to debug it there: folded on GitHub Actions. The end of its log follows its name, padded to
    `tag`, like the other lines of its build; the whole log is as xcraft log shows it. Both are among the messages: the
    runner of CI reads stdout and stderr apart, and would put the messages following a whole log on stdout in its
    middle, written in a pipe while they are read.
    """
    console.print(f"[bold red]✗[/] {name}: {escape(str(error))}")
    if isinstance(error, ContainerError) and not verbose:
        lines = read_tail(project.log(name), 16 * 2**20)
        if in_ci():
            fold = os.environ.get("GITHUB_ACTIONS") == "true"
            messages.file.write(f"::group::full {name} build log\n" if fold else f"full {name} build log:\n")
            messages.file.write("".join(f"{line}\n" for line in lines) + ("::endgroup::\n" if fold else ""))
        print_log_lines([*log_step(lines)[-40:], Text(f"full log: xcraft log {name}", style="dim")], name, tag)


@dataclass
class _Started:
    """A build running in a thread of the run: what it needs to be checked and cached once done, on the main thread."""

    name: str
    tree: Path
    repo: LocalRepo
    replace: list[str]
    key: str
    """The key it is built for, which another package reused meanwhile may change, see _checked()."""
    start: float
    on_line: Callable[[str], None]
    shown: ExitStack
    """Its display, closed as soon as it is done."""
    turn: ExitStack = field(default_factory=ExitStack)
    """Its turn, see progress.turn(), closed once recorded."""
    wall_start: float = field(default_factory=time.time)
    """When it started, for ccache.note_build()."""


def _priorities(project: Project, plan: list[str]) -> dict[str, float]:
    """Return the priority of each package of `plan` to start: the expected duration of the longest chain of builds
    it starts, itself and the packages built against it, from the durations of their last builds.
    """
    durations = {n: previous_duration(project, n) or 60 for n in plan}
    built_against: dict[str, set[str]] = {n: set() for n in plan}
    for name in plan:
        for dep in project.planned_deps[name]:
            if dep in built_against:
                built_against[dep].add(name)
    priorities: dict[str, float] = {}
    for name in reversed(plan):
        priorities[name] = durations[name] + max((priorities.get(d, 0) for d in built_against[name]), default=0)
    return priorities


def _default_jobs() -> int:
    """Return how many packages build at once by default: a third of the processors, rounded, as a build alone keeps
    about 4 of them busy on average, its configure script, links, tests and packaging mostly on one, measured with 8
    processors; and one by 4 GiB of memory at most, as each one runs its compilers on all the processors, and links
    the large packages with LTO.
    """
    try:
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    except (ValueError, OSError):  # not known
        memory = 2**10
    return max(1, min(round((os.cpu_count() or 1) / 3), memory // 4))


@dataclass
class _Run:
    """A run of builds, of the packages as they were at the start, with the `hashes` of their directories: the `keys`
    of all the packages, and the suffixes `autorev` of the development builds `dev`, follow the lock, which the builds
    change.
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
    lint_dev: bool = False
    reuse: bool = True
    """Whether the rebuilds the same as the builds of the main branch reuse those, see _reproduced()."""
    dune_cache: bool = False
    """Whether the development builds have the cache of dune, see rpmbuild.DUNE_CACHE."""
    again: bool = False
    """Whether the reused builds are made again too, rather than failing, like those xcraft reproduce compares."""
    width: int = 0
    """The least width of the names of the packages, which their lines follow, see tag."""
    jobs: int = 1
    """How many packages build at once, see build()."""
    results: dict[str, Result] = field(default_factory=dict)
    stored: dict[str, bool] = field(default_factory=dict)
    """Whether the remote storage has the builds, by `<name>/<key>`."""
    prefetched: set[str] = field(default_factory=set, init=False)
    """The builds fetched at the start, by `<name>/<key>`, shown as fetched at their turn, see _done()."""
    use_remote: bool = field(default=False, init=False)
    recorded: bytes = field(default=b"", init=False)
    """The state of the lock of the `keys`, see _lock_state()."""
    unrecorded: list[str] = field(default_factory=list, init=False)
    """The packages fetched, whose builds are recorded together, see _record_fetched()."""
    step: int = field(default=0, init=False)
    """The packages built so far, for their step numbers."""
    steps: int = field(default=0, init=False)
    """The packages of the plan to build, as known so far, for their step numbers, see _to_build()."""
    counted: dict[str, str] = field(default_factory=dict, init=False)
    """The keys of the packages of the plan to build, as known at the start."""
    linted: dict[str, bool] = field(default_factory=dict, init=False)
    """Whether rpmlint found errors in the specs of the packages to build, see _lint_specs()."""
    board: Board | None = field(default=None, init=False)
    """The board of the builds, on a terminal, see display.board()."""
    tag: int = field(default=0, init=False)
    """The width of the names of the packages, which their lines follow, see _shown()."""
    expected: dict[str, float] = field(default_factory=dict, init=False)
    """The expected durations of the packages to build, as known at the start, which the board shows the progress of."""
    pending: list[str] = field(default_factory=list, init=False)
    """The packages of the plan not started yet, the one starting the longest chain of builds first."""
    running: dict[Future[None], _Started] = field(default_factory=dict, init=False)
    """The builds running, by their futures."""
    needs: dict[str, set[str]] = field(default_factory=dict, init=False)
    """The packages of the plan each one is built against, at the start, for the time left, see _left()."""
    known: set[str] = field(default_factory=set, init=False)
    """The packages of the plan and those they need, at the start, see _unplanned()."""
    requeued: set[str] = field(default_factory=set, init=False)
    """The packages put back in the queue, once each, to wait for packages of the plan, see _start()."""

    def build(self, plan: list[str]) -> list[Result]:
        """Build the packages of `plan`, `jobs` at once, and return how it went, see xcraft.builds.scheduler.build().

        A package starts once the packages of `plan` it needs are done, the one starting the longest chain of builds
        first. The builds only run their containers in threads: the main thread does the rest, one package at a time,
        like the recordings in the lock, and the checks and caching of the builds.
        """
        project = self.project
        self.use_remote = self.fetch != "none" and bool(project.config.remote)
        self._ask_storage(plan)
        self.recorded = _lock_state(project)
        self.step = 0
        self.counted = {name: self.keys[name] for name in plan if self._to_build(name)}
        self.steps = len(self.counted)
        # those surely built, before their builds; the others at their turn, unless fetched
        self.tag = max([self.width, *map(len, plan)])  # before the lines of the linting of the specs
        self._lint_specs([n for n in plan if self._to_build(n) and (n in self.autorev or not self.use_remote)])
        priorities = _priorities(project, plan)
        pending = self.pending = sorted(plan, key=lambda n: -priorities[n])
        running = self.running
        self.needs = {n: project.planned_deps[n] & set(plan) for n in plan}
        self.known = reachable(project.planned_deps, plan)
        self.expected = {n: previous_duration(project, n) or 0 for n in plan if self._to_build(n)}
        with (
            ThreadPoolExecutor(self.jobs) as pool,
            board("Building", sum(self.expected.values()), self.jobs, left=self._left) as self.board,
        ):
            try:
                while pending or running:
                    while len(running) < self.jobs and (name := self._startable(pending, set(plan), running)):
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
                        for future in wait(running, return_when=FIRST_COMPLETED)[0]:
                            self._done_with(self._finish(running.pop(future), future))
                            self._summarize()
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

    def _ask_storage(self, plan: list[str]) -> None:
        """Ask the remote storage at once for the builds of `plan` not cached, with the keys of the start, which may
        change after: which it has with `fetch` needed, see _from_storage(), and else fetched, but those of `autorev`.
        """
        if not self.use_remote:
            return
        missing = [name for name in plan if not cached_build(self.project, name, self.keys[name]).exists()]
        if self.fetch == "needed":
            self.stored = stored(self.project, missing, self.keys)
        elif missing := [name for name in missing if name not in self.autorev and not self._cached(name)]:
            self.prefetched = _fetched_builds(self.project, missing, self.keys)

    def _startable(self, pending: list[str], plan: set[str], running: dict[Future[None], _Started]) -> str | None:
        """Return the first package of `pending` whose packages of the `plan` it needs are done, if any, or the first
        one when nothing is `running`, as before the builds ran at once.
        """
        if ready := next(
            (n for n in pending if all(d in self.results for d in self.project.planned_deps[n] & plan)), None
        ):
            return ready
        return pending[0] if pending and not running else None

    def _left(self) -> float:
        """Return the expected time left: that of the builds running, and of those pending started as they would be,
        `jobs` at once, once what they are built against is done, the longest chains first, from the durations of their
        last builds. Called by the board, in its thread: on copies of what the main thread changes.
        """
        now, clock, done = time.monotonic(), 0.0, set(self.results)
        running = {s.name: max(self.expected.get(s.name, 0) - (now - s.start), 0) for s in list(self.running.values())}
        pending = list(self.pending)
        while pending or running:
            for name in [n for n in pending if self.needs[n] <= done][: self.jobs - len(running)]:
                pending.remove(name)
                running[name] = self.expected.get(name, 0)
            if not running:  # what is pending waits for what nothing runs, as the builds would not
                break
            step = min(running.values())
            clock += step
            for name, left in list(running.items()):
                if left <= step:
                    del running[name]
                    done.add(name)
                else:
                    running[name] = left - step
        return clock

    def _done_with(self, result: Result) -> None:
        """Take the `result` of a package, counting its expected duration as done on the board when it was to build and
        is built, or out of its total when it is not, like fetched from the remote storage, or skipped.
        """
        self.results[result.name] = result
        if self.board and (expected := self.expected.pop(result.name, 0)):
            if result.status == "built":
                self.board.done += expected
            else:
                self.board.total -= expected

    def _summarize(self) -> None:
        """Show the counts of the builds on the board: those finished out of those to build, like their steps, without
        the packages cached, nor those fetched instead, and those failed, if any: the running ones have their lines.
        """
        if self.board:
            counts = Counter(r.status for r in self.results.values())
            failed = counts["failed"] + counts["skipped"]
            self.board.summary = f"{self.step - len(self.running)}/{self.steps}" + (
                f", [red]{failed} failed[/]" if failed else ""
            )

    def _start(self, name: str) -> Result | _Started | None:
        """Return the result of `name`, unless it is to build: then start its build, and return it, see _finish(). It
        is not built when it is done, in the remote storage, or not to build, like when it reuses the build of the
        main branch, made by CI. It counts in the steps the board shows, the packages to build: those counted to build
        but not built, like those fetched or skipped, are counted out. What the builds of its dependencies fetched
        generated may change its key, like to the one of the build of the main branch it reuses: it is looked for again
        then. It may also make it need packages of the plan not done yet: None then, once, to put it back in the queue.
        """
        project = self.project
        turn = ExitStack()
        turn.enter_context(progress.turn(project, name))
        try:
            while True:
                self._refresh()
                if result := self._done(name) or self._from_storage(name) or self._not_built(name):
                    self._show_kept(result)
                    self.steps -= name in self.counted
                    return result
                if result := self._lint_failed(name):
                    self.steps -= name in self.counted
                    return result
                key = self.keys[name]
                if self.use_remote:
                    with for_package(name, self.tag):
                        self._fetch_for(name)
                if result := self._unfetched(name):
                    self.steps -= name in self.counted
                    return result
                self._record_fetched()  # for its build root, with what the builds of its dependencies generated
                if self.keys[name] == key:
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
        finally:
            turn.close()

    def _waited(self, name: str) -> list[str]:
        """Return the packages of the plan `name` needs now, not done yet: what the builds fetched for it recorded may
        add some, after it was started, like packages of ours the builds it needs wait for, see Project.planned_deps.
        """
        deps = self.project.planned_deps
        return sorted(reachable(deps, deps[name]) & self.needs.keys() - self.results.keys() - {name})

    def _unplanned(self, name: str) -> list[str]:
        """Return the packages of ours `name` needs now, without builds, that it did not need at the start: what the
        builds recorded may add some, like what rpm generated resolved to an upstream package of the same name, or
        waiting for a package of ours, see Project.planned_deps.
        """
        deps = self.project.planned_deps
        return sorted(d for d in reachable(deps, deps[name]) - self.known if self._to_build(d))

    def _show_kept(self, result: Result) -> None:
        """Show that the package of `result`, to build at the start, keeps the build of the main branch, as packages it
        is built against, which are logged, reuse theirs since, see _reproduced().
        """
        project, name = self.project, result.name
        if result.failed or self.counted.get(name) in (None, self.keys[name]) or not (fork := buildid.base(project)):
            return
        needed = reachable(project.deps, project.deps[name])
        reused = sorted(n for n in needed if n in self.results and self.results[n].status == "reused")
        if reused and (i := fork.ids.get(name)) and self.keys[name] == f"{i.key}+b{i.build}":
            console.print(f"[green]=[/] {name} [green]keeps its build +b{i.build}[/]")
            log.debug("%s not built, as %s reused", name, ", ".join(reused))

    def _failed(self, name: str, error: Exception) -> Result:
        """Show why the build of `name` failed, see _show_failure(), and return its result."""
        _show_failure(self.project, name, error, verbose=self.verbose, tag=self.tag)
        return Result(name, "failed")

    def _launch(self, name: str) -> Result | _Started:
        """Start the build of `name`, see _run_build(), and return it, or its failure."""
        project = self.project
        built_image(project)  # only when a package is to build, rather than cached, fetched or stored: failing all
        start = time.monotonic()
        try:
            pinned.repository(project)  # here, for the build: checking it runs a container of its own, once
            if error := project.packages[name].error:
                raise BuildError(error)
            with for_package(name, self.tag):
                replace = root_replacements(resolved_root(project, name), name)
                tree = prepare_tree(project, name, self.hashes[name])
                repo = deps_repo(project, name, self.keys)
                repo.index()  # here: indexing runs a container of its own
        except (OSError, RuntimeError, ValueError) as e:
            return self._failed(name, e)
        shown = ExitStack()
        on_line = shown.enter_context(_shown(project, name, self.tag, whole=self.verbose))
        return _Started(name, tree, repo, replace, self.keys[name], start, on_line, shown)

    def _run_build(self, started: _Started) -> None:
        """Run the build of `started`, in a thread: against the builds of its dependencies, in its repository."""
        project, name = self.project, started.name
        run_build(
            project,
            name,
            started.repo,
            "a",
            replace=started.replace,
            suffix=release_suffix(started.key),
            nocheck=self._nocheck(name),
            fast=name in self.autorev,
            cached_dune=self.dune_cache and name in self.autorev,
            log=project.log(name),
            on_line=started.on_line,
        )

    def _lint_specs(self, names: list[str]) -> None:
        """Lint the specs of `names`, but those that cannot be parsed, which fail to build, and show what rpmlint
        found: the spec of one package after its name, like the lines of its build.
        """
        project = self.project
        if not (names := [n for n in names if n not in self.linted and not project.packages[n].error]):
            return
        specs = {n: [lint.spec(project, n)] for n in names}
        if len(names) > 1:
            self.linted |= lint.findings(project, specs, show="linting the specs", width=self.tag)
            return
        with for_package(names[0], self.tag):
            self.linted |= lint.findings(project, specs, show=f"linting the spec of {names[0]}", width=self.tag)

    def _lint_failed(self, name: str) -> Result | None:
        """Return the result of `name` when rpmlint found errors in its spec, failed for a final build: a development
        build only shows them.
        """
        self._lint_specs([name])
        if name in self.autorev or not self.linted.get(name):
            return None
        return self._failed(name, BuildError("rpmlint found errors in its spec"))

    def _lint_binaries(self, name: str, tree: Path) -> None:
        """Lint the binary packages of the build of `name` in `tree`, those of the final builds, or of all with
        `lint_dev`, and show what rpmlint found: raise for the errors of a final build, not to cache it.
        """
        if name in self.autorev and not self.lint_dev:
            return
        files = {name: lint.binaries(tree / "RPMS")}
        failed = lint.findings(self.project, files, show=f"linting the packages of {name}", width=self.tag)[name]
        if name not in self.autorev and failed:
            msg = "rpmlint found errors in its packages"
            raise BuildError(msg)

    def _nocheck(self, name: str) -> bool:
        """Return whether `name` is built without the tests of its spec: a development build with `nocheck`, while
        the final builds, which may be pushed and published, always run them.
        """
        return self.nocheck and name in self.autorev

    def _refresh(self) -> None:
        """Compute the `keys` and the suffixes `autorev` again when the builds changed the lock: not with the packages,
        as they were at the start.
        """
        if (state := _lock_state(self.project)) != self.recorded:
            resolution.prepare(self.project)
            (self.keys, self.autorev), self.recorded = dev_keys(self.project, self.dev, self.hashes), state

    def _done(self, name: str) -> Result | None:
        """Return the result of `name` when it is not to build: failed, as it or one of its dependencies changed since
        they had their `hashes`, fetched at the start, or cached.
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
        """Return whether `name` is to build, as known now: not cached, nor known in the remote storage."""
        return not self._cached(name) and not self.stored.get(f"{name}/{self.keys[name]}", False)

    def _cached(self, name: str) -> bool:
        """Return whether `name` has a cached build to use: with the tests its spec asks for, unless --nocheck, and as
        its manifest lists it.
        """
        remove_unusable_builds(self.project, name, self.keys[name])  # its key may have changed since the start
        if not cached_build(self.project, name, self.keys[name]).exists():
            return False
        return self._nocheck(name) or not untested(self.project, name, self.keys[name])

    def _from_storage(self, name: str) -> Result | None:
        """Return the result of `name` when the remote storage has its build: fetched, or only noted there with `fetch`
        needed, as `stored` says, or asked now.
        """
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

    def _reused(self, name: str) -> bool:
        """Return whether `name` reuses the build of the main branch, with its current key: what the builds recorded may
        have ended its reuse since the build IDs were updated.
        """
        i = buildid.read(self.project).get(name)
        return bool(i and i.accepts and self.keys[name] == f"{i.key}+b{i.build}")

    def _not_built(self, name: str) -> Result | None:
        """Return the result of `name` when it is not to build: skipped, as dependencies failed or are to build
        again, or failed without `build_missing`, or when it reuses the build of the main branch, but `again`.
        """
        deps = self.project.planned_deps[name]
        if failed := sorted(dep for dep in deps if dep in self.results and self.results[dep].failed):
            console.print(
                f"[yellow]-[/] {name} [yellow]skipped[/]: required builds did not complete: {', '.join(failed)}"
            )
            return Result(name, "skipped")
        if self.build_missing and (self.again or not self._reused(name)):
            return None
        arch, main = self.project.arch, self.project.config.main_branch
        found = f"no build for {arch} in the remote storage" if self.use_remote else f"not built for {arch}"
        why = (
            f"It reuses a build of {main}, and a reused build is never rebuilt."
            if self.build_missing
            else "This command does not build."
        )
        unused = "" if self.use_remote else ", and the remote storage is not used"
        return self._failed(name, BuildError(f"{found}{unused}. {why}"))

    def _fetch_for(self, name: str) -> None:
        """Fetch from the remote storage what the build of `name` needs: the compiler cache of the storage, without
        one, and the builds of its dependencies only there, see Fetch, and of the packages of ours they wait for, see
        Project.planned_deps.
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
        """Return the failure of `name` when builds it needs, noted in the remote storage, were not fetched, see
        _fetch_for(): not built without them.
        """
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
        again once those are built or fetched, before the builds installing them, whether they alone provide it or
        not, which dnf finds.
        """
        project = self.project
        provided = {c for c, ps in providers(project.packages).items() if ps & {*names}}
        owners = {b.name: n for n, package in project.parsed.items() for b in package.binaries}
        return sorted({owners[b] for b, missing in project.waits.items() if b in owners and provided & {*missing}})

    def _record_fetched(self) -> None:
        """Record what rpm generated for the builds fetched since the last time, together, before a build, which may
        need them, and else at the end, see _recorded_again(): once, rather than after each fetch, with only some of
        our builds there, which what they generated may resolve to. Their builds are the main branch's, which CI
        recorded, with all ours there too, like in a new checkout once all are fetched. Those waiting for them are
        recorded again, see _waiting_for().
        """
        if self.unrecorded:
            names = [*self.unrecorded, *self._waiting_for(self.unrecorded)]
            record_rpm_deps(self.project, names, self.keys, quiet=True)
            self.unrecorded.clear()
            self._refresh()

    def _finish(self, started: _Started, future: Future[None]) -> Result:
        """Return the result of the build of `started`, done in `future`, once checked and cached, and show it.

        It only got the builds of its dependencies. What its build found is
        recorded in the lock: its dynamic BuildRequires, even when it fails, and
        what rpm generated for its binary packages. It is not cached when its spec
        directory changed during the build, when its build root is not the one
        resolved for it, or when it did not make the packages parsed from its
        spec (see xcraft.builds.checks). It is to build again when it found what changes
        its build root, after the packages it needs, or its build number. The keys
        are those of the `hashes` of the package directories at the start of the
        builds, computed again with them when the build changes the lock.
        """
        project, name, tree = self.project, started.name, started.tree
        started.shown.close()
        try:
            try:
                future.result()
            except ContainerError as e:
                # those it asked for before failing, maybe for one of ours not among its dependencies
                if (tree / "buildrequires.txt").exists() and record_dynamic(project, name, tree):
                    msg = (
                        f"{e}. Its new dynamic BuildRequires are now in the lock, so it is rebuilt once they are built."
                    )
                    raise BuildRootChangedError(msg) from None
                raise
            with for_package(name, self.tag):
                ccache.note_build(project, name, started.wall_start)
                keys = self._checked(name, tree, started.key)
                self._lint_binaries(name, tree)
                self._cache(name, keys[name], tree)
                # with those waiting for it, see _waiting_for(), and _recorded_again()
                if record_rpm_deps(project, [name, *self._waiting_for([name])], keys, quiet=True):
                    self._refresh()  # locking what it needs before the next build is checked, which resolves
                keep_built(project, self.dev, self.autorev, [name], self.hashes)
                reproduced = self._reproduced(name, keys[name])
        except BuildRootChangedError as e:
            console.print(f"[yellow]↻[/] {name}: {escape(str(e))}")
            return Result(name, "again")
        except (OSError, RuntimeError, ValueError) as e:  # ValueError: like invalid JSON the build wrote
            return self._failed(name, e)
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

    def _forked(self, name: str, built: str) -> str | None:
        """Return the key of the build of `name` of the main branch, where the current one forks from it, when it is
        not `built`, the key of the build just made, which the build IDs may not have yet. It is cached, or fetched from
        the remote storage: one it may reuse, see _reproduced(). Not with --locked, which forbids changing the build
        IDs, nor without `reuse`, nor after a build without the tests of its spec, which the build IDs would skip
        for good, nor when the package directory changed since, as its build cannot be reused then, nor
        when it, or a package it is built against, is linked to a source tree: the build IDs, which accept the build,
        are those of the packages as committed, not of their trees.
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
        """Return whether the build of `name` with `key`, made the same as the main branch's of the cache key `forked`,
        is accepted for its key, reusing that build, see _reproduced(): the build IDs are written only when they accept
        the key of the inputs it was built from, the package directories, the lock and the build IDs of the main branch,
        which may have changed since, and reuse that build.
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
        """Return the release suffix of the build of the main branch, see _forked(), which the build of `name` with
        `key` made again, when it reuses it now, as xcraft reuse would, see buildid.reuse(): with the same package
        directory, and the builds the same, see checks.differences(), on the architecture of the command. The keys of
        those built against it follow, and its new build is dropped. A reuse of one of them ends with the key it
        accepted: the reused build has another release than the new one, which it was accepted with.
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
        self.keys, self.autorev = dev_keys(project, self.dev, self.hashes)
        self.recorded = _lock_state(project)
        return release_suffix(forked)

    def _checked(self, name: str, tree: Path, key: str) -> dict[str, str]:
        """Check the build of `name` in `tree`, for the cache `key`, see _launch(), and return the keys, with what it
        recorded. It is to build again when its key changed during the build, like when a package it is built against
        reused its build of the main branch, see _reproduced(): made against another build, or with another release.
        """
        project, keys, suffix = self.project, self.keys, release_suffix(key)
        if keys[name] != key:
            msg = (
                "its dependencies changed during its build, like one reusing an earlier build, so it is rebuilt with "
                "its new key"
            )
            raise BuildRootChangedError(msg)
        if record_build(project, name, tree, suffix=suffix):
            keys = cache_keys(project, self.autorev, self.hashes)  # covering what the build recorded
            if release_suffix(keys[name]) != suffix:
                msg = "its dynamic BuildRequires, now in the lock, change its build number, so it is rebuilt"
                raise BuildRootChangedError(msg)
        if buildkey.directory(project, name) != self.hashes[name]:  # those of its key, staged
            msg = (
                f"{project.package_dirs[name].relative_to(project.root)} changed during the build, so it must be built "
                "again"
            )
            raise BuildError(msg)
        return keys

    def _cache(self, name: str, key: str, tree: Path) -> None:
        """Move the build of `name` in `tree` to the cache, with its `key`, and the suffixes `autorev` when it is a
        development build, signed by the key of the command, see xcraft.signing.run_signer(), once rpmbuild is gone:
        the specs never get near the key.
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
        write_build_manifest(project, name, key, new, signer)
        if name in self.autorev:
            # the suffixes of all the development builds of the run, its own and those of the dependencies built with it
            (new / "autorev").write_text(json.dumps(self.autorev, sort_keys=True))
        if self._nocheck(name):
            (new / NOCHECK).touch()
        against = {dep: self.keys[dep] for dep in sorted(project.deps.get(name, ()))}
        (new / BUILT_FROM).write_text(json.dumps({"directory": self.hashes[name], "against": against}, sort_keys=True))
        shutil.copy2(project.log(name), new / "build.log")
        if (build_dir / NOCHECK).exists() and not (new / NOCHECK).exists():
            shutil.rmtree(build_dir)  # replaced by the build with the tests of its spec
        if build_dir.exists():  # an earlier build of the same inputs
            shutil.rmtree(new)
        else:
            new.rename(build_dir)
        remove_tree(project, name)

    def _recorded_again(self) -> list[Result]:
        """Record what rpm generated for the cached builds again, and return the results: packages built or fetched now
        may provide what they could not resolve before, which changes the keys of those built against them, then built
        again, like a change of the lock during the builds, or fetched again from the remote storage.
        """
        self.unrecorded.clear()  # recorded with all the others
        cached = [n for n, k in self.keys.items() if cached_build(self.project, n, k).exists()]
        if record_rpm_deps(self.project, cached, self.keys):
            self._refresh()
        return [r if self._holds(r) else Result(r.name, "again") for r in self.results.values()]

    def _holds(self, result: Result) -> bool:
        """Return whether `result` holds with the current keys: its build still cached, or in the remote storage."""
        key = self.keys[result.name]
        if result.status == "stored":
            return bool(self.stored.get(f"{result.name}/{key}"))
        return (
            result.status not in ("built", "reused", "fetched", "cached")
            or cached_build(self.project, result.name, key).exists()
        )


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
    lint_dev: bool = False,
    reuse: bool = True,
    dune_cache: bool = False,
    again: bool = False,
    width: int = 0,
    jobs: int | None = None,
) -> tuple[list[Result], dict[str, str], dict[str, str]]:
    """Build `targets` and, unless `with_deps` is false, what they need, skipping what is cached, and return how
    it went, with the keys of all the packages, those of their builds, and the suffixes of the development builds.

    `dev` is the identifier of the development builds, see xcraft.builds.devbuilds, none for final builds. With
    `nocheck`, the development builds skip the tests of their specs, see xcraft.builds.cache.untested(): those cached
    without them are built again otherwise; the final builds, like those of the dependencies the remote storage misses,
    run them.

    What is not cached locally is fetched from the remote storage when it has it, but only the builds of the
    dependencies of the packages to build with `fetch` needed, or nothing with none: it is built then. Without
    `build_missing`, what is neither cached nor in the remote storage fails, rather than being built. When builds find
    what changes the build roots of others, the builds are planned again, once. A package whose directory, or one of
    its dependencies', changed since the start fails: the builds work on the packages as they were then.

    The build IDs are updated before the builds, and after, with what they found, or checked with --locked: all the
    builds are numbered by them. The lock must be prepared: see resolution.prepare().

    rpmlint lints the specs of the packages to build first, and the binary packages of the final builds, or of all
    with `lint_dev`, see xcraft.builds.lint: its errors fail the final builds, and only show for the development builds.

    A rebuild the same as the build of the main branch reuses it, unless not `reuse`, see _Run._reproduced(). With
    `dune_cache`, the development builds have the cache of dune, which makes them faster, but never the same. The
    reused builds, which the main branch has, are never made again, but `again`, to compare them, see
    xcraft.builds.reproduce.

    The lines of the builds follow the names of their packages, padded to the longest one, or to `width`, like for
    builds made one by one, aligned all the same.

    `jobs` packages build at once, _default_jobs() by default, those independent of each other, see _Run.build().
    """
    if dev is None:
        links.check_none(project, "final builds")
    update_build_ids(project)
    hashes = buildkey.directories(project)  # of the start, edits made since failing the builds, see _Run._done()
    for attempt in (0, 1):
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
            lint_dev=lint_dev,
            reuse=reuse,
            dune_cache=dune_cache,
            again=again,
            width=width,
            jobs=jobs or _default_jobs(),
        )
        with progress.queue(project):
            results = run.build(plan)
        keys, autorev = run.keys, run.autorev
        if attempt or all(r.status != "again" for r in results):
            break
        console.print("build inputs changed during this run; replanning the remaining builds")
    update_build_ids(project)  # with what the builds found
    # those to build again still, after the second attempt
    return [Result(r.name, "failed") if r.status == "again" else r for r in results], keys, autorev
