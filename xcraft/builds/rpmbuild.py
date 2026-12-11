"""The build trees of the packages, laid out as packaging repositories, and rpmbuild in them."""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import threading
from typing import TYPE_CHECKING

from xcraft.buildenv import localrepo, resolution
from xcraft.buildenv.container import DNF_LOCK, ROOT, local_repos, repo_file, run_container
from xcraft.builds import ccache
from xcraft.builds.cache import BuildError, cache_keys, deps_repo
from xcraft.packaging import links
from xcraft.packaging.sources import archive_name, fetch_sources, parse_manifest
from xcraft.packaging.specs import STAGED_TIME, hash_dir, main_spec

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from pathlib import Path

    from xcraft.buildenv.localrepo import LocalRepo
    from xcraft.buildenv.resolution import Resolved
    from xcraft.project import Project


def remove_tree(project: Project, name: str) -> None:
    """Remove the build tree of `name`, but the BUILD/ of a package linked to its source tree, which its next build
    continues, see xcraft.packaging.links.
    """
    tree = project.state / "build" / name
    if name not in links.links(project):
        shutil.rmtree(tree, ignore_errors=True)
        return
    for path in tree.iterdir() if tree.is_dir() else []:
        if path.name == "BUILD":
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def _replaced_archive(project: Project, name: str) -> str:
    """Return the main archive of `name`, which its source tree replaces, or nothing when another source is the same
    file.
    """
    main = archive_name(project.parsed[name].source0)
    return main if [archive_name(source) for source in project.parsed[name].sources].count(main) == 1 else ""


def prepare_tree(project: Project, name: str, expected: str | None = None) -> Path:
    """Return a fresh build tree of `name`, laid out as a packaging repository, of the files whose hash, see
    buildkey.directory(), is `expected`, if given.

    The main spec is in SPECS/, everything else in SOURCES/, with the archives
    from the source cache, downloaded when missing (see fetch_sources). The
    files have the modes 0644, or 0755 for those their owners may run, and
    0444 for the archives, the directories 0755, whatever the umask, and all
    of them have the time STAGED_TIME: the same trees for the same hash. A package
    linked to its source tree has its spec and its archive, rather than its main one,
    and keeps the BUILD/ of the previous build tree, as it was, see xcraft.packaging.links.
    """
    pkg_dir = project.package_dirs[name]
    spec = main_spec(pkg_dir)
    tree = project.state / "build" / name
    source_tree = links.source_tree(project, name)
    remove_tree(project, name)
    for directory in ("SPECS", "SOURCES"):
        (tree / directory).mkdir(parents=True)

    manifest: dict[str, str] = {}

    def stage(path: str, data: bytes, executable: bool) -> None:  # noqa: FBT001, as hash_dir() gives them
        if path == "sources":  # xcraft's, for the archives, of the manifest the hash read, not of a later read
            manifest.update(parse_manifest(data.decode()))
            return
        dest = tree / ("SPECS" if path == spec.name else "SOURCES") / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        dest.chmod(0o755 if executable else 0o644)

    staged = links.directory_hash(hash_dir(pkg_dir, project.root, stage), source_tree)
    if expected is not None and staged != expected:
        msg = f"{pkg_dir.relative_to(project.root)} changed since the builds started, so it must be built again"
        raise BuildError(msg)
    if source_tree:
        manifest.pop(_replaced_archive(project, name), None)
        links.stage(source_tree, tree / "SPECS" / spec.name, tree / "SOURCES")
    if missing := fetch_sources(project, name, manifest):
        msg = f"{', '.join(missing)} is not in the source cache, the remote storage, nor at a URL of the spec"
        raise BuildError(msg)
    for filename, digest in manifest.items():
        archive = project.source_cache / digest / filename
        # read-only: the build tree has it hard-linked, and could change it
        archive.chmod(0o444)
        localrepo.link(archive, tree / "SOURCES" / filename)
    for path in [tree, *(p for d in ("SPECS", "SOURCES") for p in [tree / d, *(tree / d).rglob("*")])]:
        if path.is_dir():
            path.chmod(0o755)
        os.utime(path, (STAGED_TIME, STAGED_TIME))
    return tree


DUNE_CACHE = "export DUNE_CACHE=enabled DUNE_CACHE_ROOT=/dune-cache DUNE_CACHE_STORAGE_MODE=copy\n"
"""The cache of dune, for the development builds asking for it, like ccache's for the compilers, but kept on this
machine only: in the build environment, but not in the recipe of the builds, which it does not change. All the rules are
cached, those of the projects too: enabled-except-user-rules caches none of xapi's. One missing a dependency may get
an output of a previous build, which xcraft clean --dune-cache forgets; the final builds, without the cache, never do.
The entries are copied, from another filesystem than the build tree's. Not by default: the files dune takes from it are
read-only, and the sources of what it did not compile again miss from the debugsource packages, so that the build is
never the same as the one of the main branch, which it would reuse otherwise."""


def dune_cache(project: Project, name: str) -> Path:
    """Return the cache of dune of `name`, which its builds use, if they run dune."""
    return project.state / "dune-cache" / name


def build_container(project: Project, name: str) -> str:
    """Return the name of the container of the build of `name`."""
    return f"xcraft-{project.id}-{name}"


def run_build(
    project: Project,
    name: str,
    repo: LocalRepo,
    rpmbuild_stage: str,
    *,
    replace: list[str],
    suffix: str = "",
    nocheck: bool = False,
    fast: bool = False,
    cached_dune: bool = False,
    after: str = "",
    network: bool = False,
    volumes: Sequence[str] = (),
    log: Path | None = None,
    on_line: Callable[[str], None] | None = None,
) -> None:
    """Run rpmbuild `rpmbuild_stage` (a: all, p: prep...) in the build tree of `name`, then the `after` commands.

    The upstream packages of the root named in `replace` are replaced first by ours. `suffix` is the release suffix
    of the build, %autorev: its number, and its development build suffix, if any. With `nocheck`, rpmbuild skips
    %check. With `fast`, for the development builds, the binary packages are compressed with zstd at level 3 rather
    than 19: their packaging takes a third of the time, for packages a third bigger. With `cached_dune`, for the
    development builds of a developer iterating on a package, dune has its cache, see DUNE_CACHE. The container has
    no network but its loopback interface, but with `network`, for the shell, whose rpmbuild has it too. It has the
    other `volumes`. The output goes to `log`, or to an interactive terminal without log.
    """
    parameters = {
        "spec": main_spec(project.package_dirs[name]).name,
        "stage": rpmbuild_stage,
        "repo": repo.id,
        "lock": DNF_LOCK,
        "autorev": suffix,
        "replace": " ".join(replace),
        # the options of rpmbuild of build.sh, whose changes would build everything again: with --noclean, the
        # directory of the sources of a package linked to its source tree is kept, which rpmbuild -ba removes
        "arch": project.arch,
        "nocheck": " ".join(
            filter(None, ["--nocheck" if nocheck else "", "--noclean" if name in links.links(project) else ""])
        ),
    }
    script = "".join(f"{p}={shlex.quote(value)}\n" for p, value in parameters.items()) + f". /xcraft/build.sh\n{after}"
    if fast:
        # not in the recipe of the builds: the packages have the same contents, and development builds stay local
        script = f"echo '%_binary_payload w3T.zstdio' >> {ROOT}$HOME/.rpmmacros\n{script}"
    if size := project.config.ccache_size.get(name):
        # not in the recipe of the builds: it does not change them
        script = f"export CCACHE_MAXSIZE={shlex.quote(size)}\n{script}"
    cache, dune = ccache.local_path(project, name), dune_cache(project, name)
    cache.mkdir(parents=True, exist_ok=True)
    dune.mkdir(parents=True, exist_ok=True)
    tree = project.state / "build" / name
    volumes = [f"{tree}:/build", f"{cache}:/ccache", f"{dune}:/dune-cache", *repo.volumes(), *volumes]
    try:
        run_container(
            project,
            (DUNE_CACHE if cached_dune else "export DUNE_CACHE=disabled\n") + script,
            container=build_container(project, name),
            volumes=volumes,
            network=network,
            log=log,
            on_line=on_line,
            install=True,
        )
    finally:
        with contextlib.suppress(OSError):  # but those of the builds with dune
            dune.rmdir()


def root_replacements(resolved: Resolved, name: str) -> list[str]:
    """Return the upstream packages of the root to replace by ours in the `resolved` build root of `name`: of their
    names, or obsoleting them, which dnf distro-sync installs rather than them, like xcp-ng-release almalinux-release.
    """
    return sorted({*resolved.ours.get(name, []), *resolved.obsoleted.get(name, [])} & set(resolved.root))


REFRESH = ".xcraft-refresh"
"""The file of the build tree of a package linked to its source tree, see xcraft.packaging.links, by which its shell
asks for its archive again, see _refreshing(), and the host tells its error, in REFRESH.error, if any."""
REFRESHED_RPMBUILD = f"""
rpmbuild() {{{{
    : > /build/{REFRESH}
    for _ in $(seq 3600); do [ -e /build/{REFRESH} ] || break; sleep 0.1; done
    if [ -e /build/{REFRESH} ]; then
        echo "could not refresh the source tree archive. Is xcraft shell still running on the host?" >&2
        return 1
    fi
    if [ -e /build/{REFRESH}.error ]; then
        cat /build/{REFRESH}.error >&2
        rm -f /build/{REFRESH}.error
        return 1
    fi
    local undefined parsed
    undefined=$(sed 's/^/--undefine /' /etc/xcraft/undefined.list)
    parsed=$(python3 /xcraft/chroot.py rpmspec -P $undefined /build/SPECS/{{spec}} </dev/null) \\
        && printf '%s\\n' "$parsed" | python3 /xcraft/{links.SYNC} && command rpmbuild --noclean "$@"
}}}}
"""
"""The rpmbuild of the shell of a package linked to its source tree, with its `{spec}`: with the archive of the tree as
it is then, its directories synchronized with it, and kept, like a build."""


@contextlib.contextmanager
def _refreshing(project: Project, name: str, tree: Path) -> Generator[None]:
    """Make the archive of the source tree of `name` in its build tree `tree` again, whenever its shell asks,
    meanwhile, see REFRESH: with the files of the tree as they are then, like a build, rather than as they were when
    the shell opened, pushed again to a builder, see links.pushed_again().
    """
    request, stop = tree / REFRESH, threading.Event()

    def refresh() -> None:
        while not stop.wait(0.1):
            if not request.exists():
                continue
            try:
                links.archive(links.pushed_again(project, name, stop), tree / "SOURCES")
            except (links.LinkError, OSError, ValueError) as e:
                request.with_name(f"{REFRESH}.error").write_text(f"{e}\n")
            request.unlink(missing_ok=True)

    thread = threading.Thread(target=refresh, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


SHELL_COMMANDS = {
    "rpmbuild": 'exec python3 /xcraft/chroot.py rpmbuild "$@"',
    "dnf": f"exec sudo dnf --installroot={ROOT} --forcearch={{arch}} --setopt=reposdir=/etc/yum.repos.d"
    ' --setopt=cachedir=/var/cache/dnf "$@"',
    "root": 'exec python3 /xcraft/chroot.py bash -l "$@"',
}
"""The commands of the shell, before the others in its PATH, with the RPM architecture of the root in `{arch}`:
rpmbuild in the root, like the builds, dnf of the image installing in the root, and a shell in the root."""


def shell(project: Project, name: str) -> None:
    """Open a shell in the build tree of `name`, with its build dependencies installed and sources prepared.

    The shell runs in the container, with the tools of the image, and its commands act on the root where the builds
    run, see SHELL_COMMANDS: rpmbuild works on the build tree there, like in the builds, rpmbuild -ba SPECS/<spec>
    builds it again, shown before the prompt, dnf install installs other packages in the root, and root opens a shell
    in the root. The build tree is the one of the host, in .xcraft/build/, where its files can be edited, and its
    packages are. Its dependencies are their development builds, as last built, if any. dnf has the upstream
    repositories too, disabled, to try the packages not pinned yet: dnf --enablerepo='*' install <package>. For a
    package linked to its source tree, rpmbuild unpacks the tree as it is when it runs, see _refreshing() and
    REFRESHED_RPMBUILD.
    """
    from xcraft.builds.devbuilds import built_dev_suffixes  # noqa: PLC0415, which imports the builds

    repo = deps_repo(project, name, cache_keys(project, built_dev_suffixes(project)))
    tree = prepare_tree(project, name)
    replace = root_replacements(resolution.resolve(project), name)
    spec = main_spec(project.package_dirs[name]).name
    # the labels dim, the path bold, the command bold cyan: on a terminal, without NO_COLOR, like xcraft's console
    rows = [
        ("build tree", f"{tree}, on the host", "bold"),
        ("to build", f"rpmbuild -ba SPECS/{spec}", "cyan"),
        ("to install", "dnf install <package>, in the root of the builds", "cyan"),
        ("not pinned", "dnf --enablerepo='*' install <package>", "cyan"),
        ("in the root", "root, a shell where the builds run", "cyan"),
    ]
    upstream = repo_file(project, enabled=False)
    linked = name in links.links(project)
    after = (
        f"printf %s {shlex.quote(upstream)} | sudo tee /etc/yum.repos.d/upstream.repo >/dev/null"
        f" && echo '%_topdir /build' > {ROOT}$HOME/.rpmmacros && mkdir -p ~/bin"
        + "".join(
            f" && printf '#!/bin/bash\\n%s\\n' {shlex.quote(command.format(arch=project.arch))} > ~/bin/{name}"
            f" && chmod +x ~/bin/{name}"
            for name, command in SHELL_COMMANDS.items()
        )
        + """ && echo 'PATH=~/bin:$PATH' >> ~/.bashrc"""
        + (f" && printf %s {shlex.quote(REFRESHED_RPMBUILD.format(spec=spec))} >> ~/.bashrc" if linked else "")
        + " && cd /build"
        ' && dim= bold= cyan= off= && if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then'
        " dim=$'\\e[2m' bold=$'\\e[0;1m' cyan=$'\\e[0;1;36m' off=$'\\e[0m'; fi"
        + "".join(
            f' && printf "%s%-12s%s%s%s\\n" "$dim" {shlex.quote(label)} "${style}" {shlex.quote(value)} "$off"'
            for label, value, style in rows
        )
        + " && exec bash -l"
    )
    with _refreshing(project, name, tree) if linked else contextlib.nullcontext():
        run_build(project, name, repo, "p", replace=replace, after=after, network=True, volumes=local_repos(project))
