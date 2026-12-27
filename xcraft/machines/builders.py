"""The builders: the builds of an architecture made natively on a remote host of it, over SSH, by xcraft running there
on a copy of the checkout, see docs/remote-builders-design.md.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING, NamedTuple

from pydantic import BaseModel, ConfigDict

import xcraft
from xcraft import process
from xcraft.builds import buildkey
from xcraft.builds.cache import NOCHECK, cached_builds, is_dev_build
from xcraft.builds.devbuilds import dev_counter
from xcraft.display import activity, amount, warn
from xcraft.distribution.iso import cached_iso
from xcraft.machines.hosts import Host, connected, ssh_host
from xcraft.packaging import links
from xcraft.packaging.sources import package_archives, source_path
from xcraft.storage import remote

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from xcraft.project import Project

ROOT = ".cache/xcraft/builders"
"""Where the copies of the checkouts are on the builders, by project id, relative to the home of their user."""


class UserConfig(BaseModel):
    """The configuration of the developer, out of the checkouts: $XDG_CONFIG_HOME/xcraft/config.toml."""

    model_config = ConfigDict(extra="forbid")

    builders: dict[str, str] = {}
    """The builders, by RPM architecture: a host, as given to ssh, or as ssh://[user@]host[:port]."""


def _user_config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "xcraft/config.toml"


def builders() -> dict[str, str]:
    """Return the builders by architecture: those of the configuration of the user, overridden by $XCRAFT_BUILDERS, like
    aarch64=ssh://arm64.example,x86_64_v2=, an empty host for none.
    """
    path = _user_config_path()
    found = UserConfig.model_validate(tomllib.loads(path.read_text())).builders if path.exists() else {}
    for item in filter(None, os.environ.get("XCRAFT_BUILDERS", "").split(",")):
        arch, separator, host = item.partition("=")
        if not separator:
            msg = f"$XCRAFT_BUILDERS: not <arch>=<host>: {item}"
            raise ValueError(msg)
        found[arch.strip()] = host.strip()
    return {arch: host for arch, host in found.items() if host}


def _source(work: Path) -> Path | str:
    """Return what uv tool run installs the xcraft of this process from: its commit, or a wheel of it built in `work`
    for a version under development, which the builder cannot reach, or else its version.
    """
    dist = importlib.metadata.distribution("xcraft")
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    if (vcs := direct.get("vcs_info")) and not direct["url"].startswith("file:"):
        return f"git+{direct['url']}@{vcs['commit_id']}"
    tree = Path(xcraft.__file__).resolve().parents[1]
    if vcs:  # its commit, from the repository
        repo, tree = Path(direct["url"].removeprefix("file://")), work / "tree"
        tree.mkdir()
        archive = process.run_bytes(["git", "-C", str(repo), "archive", vcs["commit_id"]])
        process.run_bytes(["tar", "-x", "-C", str(tree)], archive)
    elif "dir_info" in direct:  # a copy in site-packages, unless editable
        tree = Path(direct["url"].removeprefix("file://"))
    if not (tree / "pyproject.toml").exists():
        return f"xcraft=={dist.version}"
    process.run(["uv", "build", "--wheel", "--quiet", "--out-dir", str(work), str(tree)], capture=True)
    return next(work.glob("*.whl"))


def _xcraft(host: Host, work: Path) -> list[str]:
    """Return the command running the same xcraft as this process on `host`, by uv tool run, copying a wheel first for a
    version under development, or else the command of $XCRAFT_BUILDER_XCRAFT.
    """
    if command := os.environ.get("XCRAFT_BUILDER_XCRAFT"):
        return shlex.split(command)
    if isinstance(source := _source(work), Path):
        wheel = f"{ROOT}/wheels/{hashlib.sha256(source.read_bytes()).hexdigest()}/{source.name}"
        # by ssh, rather than rsync, which a builder to provision lacks, see provision()
        copy = f"mkdir -p {Path(wheel).parent} && cat > {wheel}.partial && mv {wheel}.partial {wheel} && pwd"
        source = f"{process.run_bytes(host.ssh(copy), source.read_bytes()).decode().strip()}/{wheel}"
    return ["uv", "--quiet", "tool", "run", "--from", str(source), "xcraft"]


class _Keys(BaseModel):
    """What xcraft keys says: the hash of the recipe of the builds, and the cache keys of the builds, by package."""

    recipe: str
    keys: dict[str, str] = {}


class BuilderError(RuntimeError):
    """Raised when a builder lacks what the builds need, or runs an xcraft of another recipe of the builds."""


TOOLS = ["podman", "gpg", "git", "rsync", "flock"]
"""What a builder needs, with uv: git above all, without which the builds would silently be final ones, with nothing to
number them against."""


def check(host: Host) -> None:
    """Check that `host` has the tools of the builds, and podman rootless, before copying."""
    tools = [*TOOLS, *([] if os.environ.get("XCRAFT_BUILDER_XCRAFT") else ["uv"])]
    script = f"PATH=$HOME/.local/bin:$PATH; for tool in {' '.join(tools)}; do command -v $tool >/dev/null || echo $tool"
    script += "; done"
    rootless = "podman info --format 'rootless {{.Host.Security.Rootless}}' 2>/dev/null || echo rootless failing"
    script += f"; command -v podman >/dev/null && {{ {rootless}; }}"
    found = process.run(host.ssh(script), check=False, capture=True).stdout.split()
    if missing := [word for word in found if word in tools]:
        msg = f"the builder {host.name} lacks {', '.join(missing)}: install them there, or run xcraft doctor --fix"
        raise BuilderError(msg)
    if "false" in found:
        msg = f"podman of the builder {host.name} runs as root, but it must run rootless: build as another user"
        raise BuilderError(msg)
    if "failing" in found:
        msg = f"podman of the builder {host.name} does not work rootless: run xcraft doctor --fix"
        raise BuilderError(msg)


LOW_SPACE = 10 * 2**30
"""The free space of a builder, in the home of its user, below which a command there warns: a large build, like the
kernel, may need more."""


def check_space(host: Host) -> None:
    """Warn when `host` has less than LOW_SPACE free, before a command fills its disk."""
    free = int(process.run(host.ssh("df -Pk . | awk 'NR == 2 {print $4}'"), capture=True).stdout) * 1024
    if free < LOW_SPACE:
        warn(
            f"the builder {host.name} has {amount(free)} free in its home: a large build may fill it. xcraft clean "
            "frees some, and xcraft clean --keep-days 0 more"
        )


ROOM = 256 * 2**20
"""The free space xcraft clean needs on a builder, for the copy of the checkout, xcraft and its caches."""

_MAKE_ROOM = """short() { [ "$(df -Pk . | awk 'NR == 2 {print $4}')" -lt "$room" ]; }
short || exit 0
if [ "$shared" = 1 ]; then
    for volume in $(podman volume ls -q --filter name=^xcraft-dnf-); do
        cache=$(podman volume inspect --format '{{.Mountpoint}}' "$volume") &&
            podman unshare flock -w 60 "$cache/.xcraft.lock" find "$cache" -path '*/packages/*.rpm' -delete &&
            echo "the downloads of $volume"
    done
fi
cd "$copy/.xcraft" 2>/dev/null || exit 0
for tree in build/*/ ccache/*/; do
    tree=${tree%/}
    [ -d "$tree" ] || continue
    used=$(stat -c %Y "last-use/$tree" "$tree/xcraft-last-build" "$tree" 2>/dev/null | sort -n | tail -n 1)
    echo "$used $tree"
done | sort -n | while read -r _ tree; do
    short || break
    rm -rf "$tree" "last-use/$tree" && echo ".xcraft/$tree"
done
"""
"""Free $room KiB on a builder, only by removing files, as nothing can be written on a full disk, and tell what was
removed: the RPMs dnf downloaded, if $shared, then the build trees and compiler caches of $copy, the least recently used
first, until there is enough room."""


def _make_room(host: Host, remote: str, *, shared: bool) -> None:
    """Make room on `host` for a cleanup, when its disk is full, see _MAKE_ROOM."""
    script = f"room={ROOM // 1024} copy={remote} shared={int(shared)}\n{_MAKE_ROOM}"
    if removed := process.run(host.ssh(script), capture=True).stdout.splitlines():
        warn(f"the disk of the builder {host.name} was full. Removed first, to clean it: {', '.join(removed)}")


UV_INSTALLER = "https://astral.sh/uv/install.sh"


def provision(name: str) -> None:
    """Make the builder `name` able to build from an SSH account with sudo: install uv for the user, if missing, then
    run xcraft doctor --fix --builder there, which installs the rest, asking for the password of sudo, and configures
    podman.
    """
    with tempfile.TemporaryDirectory(prefix="xcraft-builder-") as tmp, connected(ssh_host(name)) as host:
        install = f"curl -LsSf {UV_INSTALLER} | sh || wget -qO- {UV_INSTALLER} | sh"
        with activity(f"installing uv on {name}, if missing"):
            process.run(host.ssh(f"PATH=$HOME/.local/bin:$PATH; command -v uv >/dev/null || {{ {install}; }}"))
            xcraft_command = _xcraft(host, Path(tmp))
        doctor = shlex.join([*xcraft_command, "doctor", "--fix", "--builder"])
        # with a terminal, for the confirmation and sudo; what it could not fix, xcraft doctor tells after
        process.run(
            ["ssh", "-t", *host.options, host.destination, f"PATH=$HOME/.local/bin:$PATH {doctor}"], check=False
        )


def _push_source_tree(project: Project, host: Host, name: str, tree: Path, path: str) -> None:
    """Push the source tree `tree` that `name` is linked to, as it is now, to its repository `path` on `host`, or raise
    a LinkError when it is another one now, or none.
    """
    if not (source_tree := links.source_tree(project, name)) or source_tree.path != tree:
        now = f"is now linked to {source_tree.path} rather than" if source_tree else "is no longer linked to"
        msg = f"{name} {now} {tree}. Run the xcraft command again, like xcraft shell."
        raise links.LinkError(msg)
    links.push(source_tree, f"{host.destination}:{path}", shlex.join(["ssh", *host.options]))


_REPOSITORIES = """cd {remote}/.xcraft && mkdir -p source-trees && cd source-trees || exit 1
for tree in *; do
    case $tree in *.git) ;; *) rm -rf "$tree";; esac
    case " {names} " in *" ${{tree%.git}} "*) ;; *) rm -f "$tree/xcraft-tree";; esac
done
for name in {names}; do
    IFS= read -r tree
    git init -q --bare "$name.git" && git -C "$name.git" config receive.shallowUpdate true || exit 1
    if [ "$(cat "$name.git/xcraft-tree" 2>/dev/null)" != "$tree" ]; then
        rm -rf "../build/$name" && printf '%s\\n' "$tree" > "$name.git/xcraft-tree" || exit 1
    fi
done
pwd
"""
"""Make the repositories of the source trees in a copy, and tell where they are. The trees come on its input, for the
build tree of a package linked to another one before to be removed, as xcraft link does."""


def _copy_source_trees(project: Project, host: Host, remote: str) -> dict[str, tuple[Path, str]]:
    """Push the source trees the packages are linked to into repositories of the copy `remote` on `host`, and point its
    links.json to them, and return them, with where they are there: the same commits there, for builds of the same keys.
    """
    if not (linked := links.links(project)):
        process.run(host.ssh(f"cd {remote}/.xcraft && rm -f links.json source-trees/*.git/xcraft-tree"), capture=True)
        return {}
    script = _REPOSITORIES.format(remote=remote, names=shlex.join(linked))
    trees = "".join(f"{tree}\n" for tree in linked.values())
    there = process.run(host.ssh(script), capture=True, input=trees).stdout.strip()
    paths = {name: f"{there}/{name}.git" for name in linked}
    for name, path in paths.items():
        _push_source_tree(project, host, name, linked[name], path)
    with tempfile.TemporaryDirectory(prefix="xcraft-link-") as tmp:
        (Path(tmp) / "links.json").write_text(json.dumps(paths, indent=1, sort_keys=True))
        host.rsync(f"{tmp}/links.json", f"{host.destination}:{remote}/.xcraft/links.json")
    return {name: (linked[name], path) for name, path in paths.items()}


_REQUESTS = f"""cd {{trees}} || exit 1
while echo; do
    for request in *.git/{links.REQUEST}; do
        [ -e "$request" ] && mv "$request" "$request.taken" && echo "${{{{request%%.git/*}}}}"
    done
    sleep 0.2
done
"""
"""Tell the packages whose source trees the builder asks for, see links.REQUEST, until nobody reads it."""


@contextmanager
def _pushing(project: Project, host: Host, source_trees: dict[str, tuple[Path, str]]) -> Generator[None]:
    """Push the source tree of a linked package to `host` whenever its shell there asks meanwhile, telling it once done,
    or the error.
    """
    if not source_trees:
        yield
        return
    trees = shlex.quote(str(Path(next(iter(source_trees.values()))[1]).parent))
    watcher = process.popen(host.ssh(_REQUESTS.format(trees=trees)), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)

    def answer() -> None:
        for name in filter(None, (line.strip() for line in watcher.stdout or [])):
            error, (tree, path) = "", source_trees[name]
            try:
                _push_source_tree(project, host, name, tree, path)
            except (links.LinkError, OSError, ValueError) as e:
                error = str(e) or repr(e)
            request = shlex.quote(f"{path}/{links.REQUEST}")
            done = f"rm -f {request}.taken"
            if error:
                done = f"cat > {request}.error && {done}"
            process.run(host.ssh(done), check=False, capture=True, input=error)

    thread = Thread(target=answer, daemon=True)
    thread.start()
    try:
        yield
    finally:
        watcher.terminate()
        thread.join()
        watcher.wait()


def _copy_git(project: Project, host: Host, remote: str) -> None:
    """Copy the .git of the checkout to its copy `remote` on `host`, or the repository of a worktree, like a workspace
    of jj, whose .git is a file naming a directory the copy would not have, nor the history the build IDs are numbered
    against. The copy gets the HEAD and the index of the worktree.
    """
    found = process.run(
        ["git", "-C", str(project.root), "rev-parse", "--absolute-git-dir", "--git-common-dir"],
        check=False,
        capture=True,
    )
    if found.returncode or not (project.root / ".git").exists():
        process.run(host.ssh(f"rm -rf {remote}/.git"), capture=True)
        return
    git_dir, common = (Path(project.root, line) for line in found.stdout.splitlines())
    process.run(host.ssh(f"cd {remote} && if [ -f .git ]; then rm .git; fi"), capture=True)
    host.rsync("--delete", "--exclude=/worktrees/", f"{common}/", f"{host.destination}:{remote}/.git/")
    if (project.root / ".git").is_file():
        host.rsync(f"{git_dir}/HEAD", f"{git_dir}/index", f"{host.destination}:{remote}/.git/")


def _ignored(project: Project) -> bytes:
    """Return the rsync patterns, each ended by NUL, of the files git ignores in the checkout: rsync reading the
    .gitignore files would take their exceptions for other rules. Their wildcards and backslashes are escaped. In bytes,
    as git gives the names.
    """
    found = subprocess.run(
        ["git", "-C", str(project.root), "ls-files", "-oiz", "--exclude-standard", "--directory"],
        check=False,
        capture_output=True,
    )
    paths = [] if found.returncode else filter(None, found.stdout.split(b"\0"))
    return b"".join(
        b"/" + (re.sub(rb"([*?[\\])", rb"\\\1", p) if re.search(rb"[*?[]", p) else p) + b"\0" for p in paths
    )


class _Copy(NamedTuple):
    """A copy of a checkout on a builder, see _copied()."""

    host: Host
    remote: str
    """Where the copy is, relative to the home of the user of the builder."""
    prefix: list[str]
    """The command of the xcraft of the builder."""
    env: str
    """The environment of the xcraft of the builder, which ssh does not give: $XCRAFT_DEV_COUNTER, if any. The copy has
    the xcraft.toml declaring the line its builds are numbered on."""
    source_trees: dict[str, tuple[Path, str]]
    """The source trees the packages are linked to, and where they are there, by package."""

    @property
    def destination(self) -> str:
        """Return the copy, for rsync."""
        return f"{self.host.destination}:{self.remote}"

    def script(self, *command: str, marker: str | None = None) -> str:
        """Return the shell script running the xcraft `command` in the copy, touching `marker` first, if given."""
        touch = f"touch {marker} && " if marker else ""
        return f"cd {self.remote} && {touch}PATH=$HOME/.local/bin:$PATH XCRAFT_PROJECT=$PWD {self.env}" + shlex.join(
            [*self.prefix, *command]
        )

    def keys(self, *options: str) -> _Keys:
        """Return what xcraft keys with `options` says in the copy."""
        return _Keys.model_validate_json(process.run(self.host.ssh(self.script("keys", *options)), capture=True).stdout)

    def run(self, *command: str, marker: str | None = None) -> int:
        """Run the xcraft `command` in the copy, with a terminal when this process has one, and return its exit code."""
        tty = ["-t", "-q"] if sys.stdout.isatty() else []
        return process.run(
            ["ssh", *tty, *self.host.options, self.host.destination, self.script(*command, marker=marker)], check=False
        ).returncode


@contextmanager
def _held(host: Host, remote: str) -> Generator[None]:
    """Hold the copy `remote` on `host` from its copy to the one of what was made there back, for other commands not to
    change it meanwhile: with flock, until its input ends, with this process.
    """
    script = f"mkdir -p {ROOT} && exec flock {remote}.lock sh -c 'echo held && exec cat >/dev/null'"
    holder = process.popen(host.ssh(script), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert holder.stdin  # noqa: S101, piped
    assert holder.stdout  # noqa: S101, piped
    try:
        with activity(f"waiting for the other commands on {host.name}"):
            if holder.stdout.readline() != "held\n":
                msg = f"could not acquire the checkout lock on {host.name}"
                raise BuilderError(msg)
        yield
    finally:
        holder.stdin.close()
        try:
            holder.wait(timeout=5)
        except subprocess.TimeoutExpired:  # interrupted while waiting, or the host not answering anymore
            holder.kill()
            holder.wait()
        holder.stdout.close()


def _copy_checkout(project: Project, host: Host, remote: str, work: Path) -> dict[str, tuple[Path, str]]:
    """Copy the checkout to `remote` on `host`, and return the source trees the packages are linked to."""
    # what the builds are copied back from, even before the first one
    process.run(host.ssh(f"mkdir -p {remote}/.xcraft/cache/builds {remote}/.xcraft/logs"), capture=True)
    destination = f"{host.destination}:{remote}"
    # by their contents: an edit may keep the size of a file, and its time, to the second rsync compares
    (ignored := work / "ignored").write_bytes(_ignored(project))
    # the ignored files excluded on this side only: deleted there, like those ignored since the last copy
    filters = ["--exclude=/.xcraft/", "--exclude=/.jj/", "--exclude=/.git", f"--filter=merge,-s {ignored}"]
    host.rsync("--delete", "--checksum", "--from0", *filters, f"{project.root}/", f"{destination}/")
    _copy_git(project, host, remote)
    if state := [p for p in ("dev-builds.json", "key") if (project.state / p).exists()]:
        host.rsync("--checksum", "--relative", *(f"{project.root}/./.xcraft/{p}" for p in state), f"{destination}/")
    return _copy_source_trees(project, host, remote)


@contextmanager
def _copied(
    project: Project,
    name: str,
    *,
    space: bool = True,
    sync: bool = True,
    make_room: Callable[[Host, str], None] | None = None,
) -> Generator[_Copy]:
    """Connect to the builder `name`, and yield its copy of the checkout, held for this command. With `sync`, the copy
    is updated first, keeping its caches, and its xcraft must have the same recipe as this one, or the build keys would
    differ. Without it, like for a dry run of xcraft clean, the copy is used as it is, and must exist. With `space`,
    warn when the disk of the builder is nearly full. `make_room` is called before the copy, which a full disk fails.
    """
    remote = f"{ROOT}/{project.id}"
    env = f"XCRAFT_DEV_COUNTER={counter} " if (counter := dev_counter()) else ""
    with tempfile.TemporaryDirectory(prefix="xcraft-builder-") as tmp, connected(ssh_host(name)) as host:
        with activity(f"checking {name}"):
            check(host)
            if space:
                check_space(host)
        with _held(host, remote):
            if make_room:
                with activity(f"checking the disk of {name}"):
                    make_room(host, remote)
            if sync:
                with activity(f"copying the checkout to {name}"):
                    source_trees = _copy_checkout(project, host, remote, Path(tmp))
            elif process.run(host.ssh(f"test -d {remote}"), check=False).returncode:
                msg = f"{name} has no copy of the checkout yet"
                raise BuilderError(msg)
            else:
                source_trees = {}
            xcraft_command = _xcraft(host, Path(tmp))
            copy = _Copy(host, remote, xcraft_command, env, source_trees)
            if sync:
                with activity(f"checking the xcraft of {name}"):
                    if (there := copy.keys("--recipe").recipe) != (here := buildkey.recipe(project)):
                        msg = (
                            f"{name} has the recipe hash {there[:12]}, not {here[:12]}. Install the same xcraft there."
                        )
                        raise BuilderError(msg)
            yield copy


_THERE = """cd {copy} 2>/dev/null || exit 0
for marker in .xcraft/build/*.turn .xcraft/build/.queue; do
    [ -e "$marker" ] && ! flock -n -s "$marker" true 2>/dev/null &&
        printf '%s\\0%s\\0' "${{marker##*/}}" "$(cat "$marker")"
done
while IFS= read -r build; do
    [ -d "$build" ] && printf 'built\\0%s\\0' "$build"
done
exit 0
"""
"""What a copy has of the builds: the markers of those running, read by flock, and those of the builds given on its
input, one path by line, which it has."""


class OnBuilder(NamedTuple):
    """The builds of a copy of the checkout on a builder."""

    building: set[str]
    """The packages being built."""
    queued: list[str]
    """The packages its running build is still to build, in order."""
    built: set[str]
    """The packages built there, of those asked about."""


def on_builder(project: Project, name: str, builds: dict[str, Path]) -> OnBuilder:
    """Return the builds of the copy of the checkout on the builder `name`: those running, and those of the cached
    `builds` it has. From their markers and directories there, without copying the checkout, which would change it under
    the build, nor running xcraft, which would wait for the build to hold the copy.
    """
    copy = f"{ROOT}/{project.id}"
    paths = {str(path.relative_to(project.root)): package for package, path in builds.items()}
    found = process.run(
        ssh_host(name).ssh(_THERE.format(copy=shlex.quote(copy))), capture=True, input="".join(f"{p}\n" for p in paths)
    ).stdout.split("\0")
    pairs = list(zip(found[0:-1:2], found[1::2], strict=True))
    markers = dict(pairs)
    return OnBuilder(
        {m.removesuffix(".turn") for m in markers if m.endswith(".turn")},
        markers.get(".queue", "").split(),
        {paths[path] for key, path in pairs if key == "built" and path in paths},
    )


_BUILT = """cd {copy}/.xcraft/cache/builds || exit 1
for build in */{arch}/*/*; do
    [ -d "$build" ] || continue
    if [ -e "$build/{nocheck}" ]; then echo "unchecked $build"; else echo "checked $build"; fi
done
"""
"""The cached builds of an architecture a copy has, by path, and whether they ran the tests of their specs."""


def _copy_builds_back(project: Project, copy: _Copy) -> None:
    """Copy back the builds of the architecture of `copy` missing here, or made here without the tests of their specs,
    moved into the cache once all came: a directory there is a finished build.
    """
    script = _BUILT.format(copy=copy.remote, arch=project.arch, nocheck=NOCHECK)
    found = [line.split(" ", 1) for line in process.run(copy.host.ssh(script), capture=True).stdout.splitlines()]
    cache = project.state / "cache/builds"
    wanted = [
        path
        for checked, path in found
        if not (cache / path).exists() or (checked == "checked" and (cache / path / NOCHECK).exists())
    ]
    if not wanted:
        return
    with project.tmp_dir("builds-back") as work:
        (work / "paths").write_text("".join(f"{path}\n" for path in wanted))
        source = f"{copy.destination}/.xcraft/cache/builds/"
        copy.host.rsync("-r", f"--files-from={work / 'paths'}", source, f"{work}/builds/")
        for path in wanted:
            (cache / path).parent.mkdir(parents=True, exist_ok=True)
            if (cache / path).exists():
                (cache / path).rename(work / "replaced")
            (work / "builds" / path).rename(cache / path)
            shutil.rmtree(work / "replaced", ignore_errors=True)


def _copy_back(project: Project, copy: _Copy, marker: str) -> None:
    """Copy back from the `copy` on a builder its builds, the logs of the builds it made, the counters, the lock
    and xcraft.builds. The logs are those newer than `marker`: not those of earlier builds there, which would replace
    newer ones here.
    """
    with activity(f"copying the builds back from {copy.host.name}"):
        host, destination = copy.host, copy.destination
        _copy_builds_back(project, copy)
        written = f"cd {copy.remote} && {{ find .xcraft/logs -maxdepth 1 -name '[!_.]*.log' -newer {marker}"
        written += f" -printf '%f\\n' 2>/dev/null; rm -f {marker}; }}"  # none when the command never started
        logs = [f"--include=/{log}" for log in process.run(host.ssh(written), capture=True).stdout.split()]
        host.rsync(*logs, "--exclude=*", f"{destination}/.xcraft/logs/", f"{project.state}/logs/")
        host.rsync("--checksum", "--ignore-missing-args", f"{destination}/.xcraft/dev-builds.json", f"{project.state}/")
        locks = [f"{destination}/{name}" for name in ("xcraft.lock", "xcraft.builds")]
        host.rsync("--checksum", "--ignore-missing-args", *locks, f"{project.root}/")


_MISSING = """mkdir -p {cache} {incoming} && cd {cache} || exit 1
while IFS= read -r path; do
    [ -e "$path" ] || printf '%s\\n' "$path"
done
"""
"""The paths given on its input that a cache of a copy lacks, with its incoming directory made."""

_PLACE = """incoming=$PWD/{incoming}
cd {cache} || exit 1
while IFS= read -r path; do
    [ -e "$path" ] || {{ mkdir -p "${{path%/*}}" && mv "$incoming/$path" "$path"; }}
done
rm -rf "$incoming"
"""
"""Move the paths given on its input from the incoming directory of a cache of a copy into the cache, once all came: a
directory in the cache is a finished build, or an archive."""


def _lacking(copy: _Copy, cache: str, paths: list[str]) -> list[str]:
    there = f"{copy.remote}/.xcraft/cache"
    script = _MISSING.format(cache=shlex.quote(f"{there}/{cache}"), incoming=shlex.quote(f"{there}/incoming/{cache}"))
    return process.run(copy.host.ssh(script), capture=True, input="".join(f"{p}\n" for p in paths)).stdout.splitlines()


def _send(project: Project, copy: _Copy, cache: str, paths: list[str], what: str) -> None:
    """Send to the `copy` on a builder the `paths` of the cache `cache` it lacks, `what` they are: to an incoming
    directory, then moved into the cache once all came.
    """
    with activity(f"sending {len(paths)} {what} to {copy.host.name}"):
        here = project.state / "cache" / cache
        copy.host.rsync(
            "--relative",
            *(f"{here}/./{p}" for p in paths),
            f"{copy.destination}/.xcraft/cache/incoming/{cache}/",
        )
        there = f"{copy.remote}/.xcraft/cache"
        script = _PLACE.format(cache=shlex.quote(f"{there}/{cache}"), incoming=shlex.quote(f"{there}/incoming/{cache}"))
        process.run(copy.host.ssh(script), capture=True, input="".join(f"{p}\n" for p in paths))


def _send_builds(project: Project, copy: _Copy, dev: str) -> None:
    """Send to the `copy` on a builder the development builds of `dev` it lacks, rather than make them again
    there: the remote storage never has them.
    """
    keys = copy.keys("--dev", dev, "--arch", project.arch).keys
    cache = project.state / "cache/builds"
    builds = [
        str(path.relative_to(cache))
        for package, key in keys.items()
        if is_dev_build(key)
        for path in cached_builds(project, package, key)
    ]
    if builds and (lacking := _lacking(copy, "builds", builds)):
        _send(project, copy, "builds", lacking, "builds")


def _send_sources(project: Project, copy: _Copy) -> None:
    """Send to the `copy` on a builder the source archives it lacks and the remote storage does not have, like
    those imported here, from git LFS, not pushed yet.
    """
    # by their paths in the cache, and in the remote storage
    archives = {
        f"{digest}/{filename}": source_path(filename, digest)
        for filename, digest in package_archives(project, project.package_dirs)
        if (project.source_cache / digest / filename).exists()
    }
    if not archives or not (lacking := _lacking(copy, "sources", sorted(archives))):
        return
    stored: set[str] = set()
    for storage in remote.storages(project):
        with suppress(remote.RemoteError, OSError):  # unreachable: sent
            stored |= remote.existing(storage, [archives[a] for a in lacking])
    if unstored := [a for a in lacking if archives[a] not in stored]:
        _send(project, copy, "sources", unstored, "source archives")


@contextmanager
def _built(
    project: Project, name: str, dev: str, command: str, args: list[str], *, dry_run: bool = False
) -> Generator[tuple[_Copy, int]]:
    """Run the xcraft `command` with `args` on the builder `name`, and yield its copy, still held, with the exit code.
    The sources and development builds the copy lacks are sent first. The builds made are copied back, even when the
    command failed, unless `dry_run`.
    """
    with _copied(project, name) as copy:
        _send_sources(project, copy)
        _send_builds(project, copy, dev)
        marker = None if dry_run else f".xcraft/logs/.run-{uuid.uuid4().hex}"  # when the command starts, in the copy
        code = copy.run(command, *args, marker=marker)
        if marker:
            _copy_back(project, copy, marker)
        yield copy, code


def build(project: Project, name: str, args: list[str], keys: list[str], dev: str) -> tuple[int, dict[str, str]]:
    """Run xcraft build and return its exit code and cache keys. A dry run requests no keys and copies nothing back."""
    with _built(project, name, dev, "build", args, dry_run=not keys) as (copy, code):
        return code, copy.keys(*keys).keys if keys and code == 0 else {}


def iso(project: Project, name: str, args: list[str], keys: Callable[[], list[str]], dev: str) -> int:
    """Run xcraft iso natively and retrieve the first image matching the keys computed with the returned locks."""
    with _built(project, name, dev, "iso", args) as (copy, code):
        if code == 0:
            isos, made = f"{copy.remote}/.xcraft/cache/isos/{project.arch}", keys()
            found = f"for k in {shlex.join(made)}; do test -f {isos}/$k/image.json && echo $k && break; done"
            if not (key := process.run(copy.host.ssh(found), capture=True).stdout.strip()):
                msg = f"no ISO to copy back from {name} (expected cache keys {', '.join(made)})"
                raise BuilderError(msg)
            tree = cached_iso(project, key)
            tree.parent.mkdir(parents=True, exist_ok=True)
            with activity(f"copying the ISO back from {name}"):
                try:
                    copy.host.rsync(f"{copy.host.destination}:{isos}/{key}/", f"{tree}/")
                except subprocess.CalledProcessError as e:
                    error = (e.stderr or "").strip() or f"rsync exited with {e.returncode}"
                    msg = f"could not copy the ISO from {name} (cache key {key}): {error}"
                    raise BuilderError(msg) from e
    return code


def reproduce(project: Project, name: str, args: list[str], dev: str) -> int:
    """Return the exit code of xcraft reproduce. Copy back the original builds and leave the rebuilds there."""
    with _built(project, name, dev, "reproduce", args) as (_, code):
        return code


def clean(project: Project, name: str, args: list[str], *, shared: bool) -> int:
    """Run xcraft clean with `args` in the copy on the builder `name`, and on the shared images and repositories there
    of the machine, and return its exit code. When its disk is full, room is made first, also in the dnf caches of the
    machine if `shared`. A dry run uses the copy as it is, and makes no room.
    """
    dry_run = "--dry-run" in args
    make_room = None if dry_run else partial(_make_room, shared=shared)
    try:
        with _copied(project, name, space=False, sync=not dry_run, make_room=make_room) as copy:
            return copy.run("clean", *args)
    except subprocess.CalledProcessError as e:
        error = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else e.stderr or ""
        raise BuilderError(error.strip() or str(e)) from e


def shell(project: Project, name: str, package: str) -> int:
    """Open xcraft shell for `package` on the builder `name` in a copy of the checkout, with the source archives here,
    and return its exit code: the builder keeps its build tree. The source trees are pushed there again for each
    rpmbuild of the shell.
    """
    with _copied(project, name) as copy, _pushing(project, copy.host, copy.source_trees):
        _send_sources(project, copy)
        return copy.run("shell", package, "--arch", project.arch, "--local")
