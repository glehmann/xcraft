"""Build and run podman images tagged by the hash of their definition. The builder maps to the user running xcraft.
Replace the base image's repositories so dnf sees only the pinned upstream packages and ours.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from pydantic import TypeAdapter

from xcraft import process
from xcraft.buildenv import host, image_copy, pinned
from xcraft.buildenv.lock import Locked, cached_lock
from xcraft.display import activity, warn
from xcraft.process import changes, read_tail, sha256_of
from xcraft.project import ProjectLockedError, own_id, write_atomically

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from xcraft.buildenv.lock import Pin
    from xcraft.project import Project, Repo

MAX_LOG_SIZE = 256 * 2**20
"""The size of a log that stops its container: the largest build logs are under 10 MiB."""

_LINE = 2**16
"""The longest part of a line of a log read at once."""

BUILDENV = Path(__file__).parent / "scripts"
"""The Containerfile of the image, and the scripts run in the containers, in /xcraft there."""

BUILD_IMAGE = "localhost/xcraft-build"
"""The name of the build environment images, tagged by what they are made of, like the side images, see
side_image()."""
IMAGE_LABEL = "xcraft"
"""The label of the images xcraft builds, by which xcraft clean finds those that lost their tag."""
IMAGE_USE = "image-use"
"""The directory of the volume of the pinned packages recording when the images were last used, by id, see
_record_use()."""


DNF_LOCK = "sudo flock /var/cache/dnf/.xcraft.lock"
"""Prefix of the dnf commands: the containers share the dnf cache volume, which dnf does not lock across them."""
ROOT = "/buildroot"
"""The root of the image the builds run in, its chroot, of the `packages` of xcraft.toml only, see
buildenv/scripts/chroot.py."""


PACKAGES = ["dnf-plugins-core", "createrepo_c", "sudo"]
"""The packages of the build environment xcraft uses: dnf builddep and repoclosure, the indexes of the local
repositories, and dnf as root. The base image has dnf and its rpm python module."""
SIDE_IMAGES = {"sign": ["rpm-sign", "gnupg2"], "lint": ["rpmlint"]}
"""The packages of the side images over the build environment image, by kind."""

RPMLINT_CHECKS = Path(__file__).parent.parent / "rpmlint"
"""xcraft's checks of rpmlint, installed in the lint image among rpmlint's own: out of BUILDENV, not to change the build
environment image, nor the cache keys."""


class ContainerError(RuntimeError):
    """Raised when a command fails in the build environment."""


class Tool(NamedTuple):
    """A static binary, in a .tar.gz archive, pinned by the SHA-256 of the archive."""

    url: str
    sha256: str


SIDE_TOOLS = {
    "lint": {
        "specls": {
            "x86_64": Tool(
                "https://github.com/glehmann/specls/releases/download/0.7.0/specls-0.7.0-x86_64-unknown-linux-musl.tar.gz",
                "0f3d520933a8fb188f1baf1733107edad8296e32cab014f2a4ca9d6193279a34",
            ),
            "aarch64": Tool(
                "https://github.com/glehmann/specls/releases/download/0.7.0/specls-0.7.0-aarch64-unknown-linux-musl.tar.gz",
                "e811131e87f50e72faf4b45eff25dfc88c197f8e46f3894f92dca40a92de3fb6",
            ),
        },
        "shellcheck": {
            "x86_64": Tool(
                "https://github.com/koalaman/shellcheck/releases/download/v0.12.0/shellcheck-v0.12.0.linux.x86_64.tar.gz",
                "11b3672390576d2dc9d7172d52d51a90f917100b07e0f840a1a96bcc6bc9294e",
            ),
            "aarch64": Tool(
                "https://github.com/koalaman/shellcheck/releases/download/v0.12.0/shellcheck-v0.12.0.linux.aarch64.tar.gz",
                "67c620344c90f87fe229844d537bc45499c9e6bb93efeb136d0ccf05b6f51aed",
            ),
        },
    }
}
"""The static binaries of the side images, by kind, name and architecture of the host, which runs them natively: specls,
the language server of the specs, and ShellCheck, which it runs on their scripts, in the lint image."""


def _tools(kind: str) -> dict[str, Tool]:
    machine = os.uname().machine
    tools = SIDE_TOOLS.get(kind, {})
    if missing := [name for name, arches in tools.items() if machine not in arches]:
        msg = f"there is no {', '.join(missing)} binary for {machine}, so the {kind} image can't be built"
        raise ContainerError(msg)
    return {name: arches[machine] for name, arches in tools.items()}


def _extract_tool(name: str, tool: Tool, directory: Path) -> None:
    """Download the static binary `name` from `tool` into `directory`, checked against its pin."""
    archive = directory / f"{name}.tar.gz"
    process.download(tool.url, archive)
    if (digest := sha256_of(archive)) != tool.sha256:
        msg = f"SHA-256 mismatch for {tool.url}\nExpected {tool.sha256}, got {digest}"
        raise ContainerError(msg)
    with tarfile.open(archive) as tar:
        member = next(m for m in tar if m.isfile() and Path(m.name).name == name)
        tar.extract(member.replace(name=name), directory, filter="data")
    archive.unlink()


def _tail(log: Path) -> str:
    """Return the end of the `log` of a failed step, to show with its error: in CI, the log is out of reach."""
    return ", which ends with:" + "".join(f"\n  {line}" for line in read_tail(log, 2**14)[-15:]) if log.exists() else ""


def repo_file(project: Project, *, enabled: bool = True) -> str:
    """Return the definition of the repositories of the build environment of the platform, disabled unless `enabled`."""
    return "".join(
        f"[{name}]\nname={name}\nbaseurl={repo.baseurl.format(arch=project.arch)}\n"
        + ("" if enabled else "enabled=0\n")
        + (f"gpgcheck=1\ngpgkey={repo.gpgkey}\n" if repo.gpgcheck else "gpgcheck=0\n")
        + (f"includepkgs={' '.join(sorted(repo.includepkgs))}\n" if repo.includepkgs else "")
        # read again each time, when local, like those changed between two commands
        + ("metadata_expire=0\n" if repo.baseurl.startswith("file://") else "")
        for name, repo in sorted(project.repos.items())  # in an order of their own, which the build keys cover
    )


def _with_host(project: Project) -> list[Project]:
    """Return the platforms of the project, and the host's, whose image parses the specs."""
    return [*project.all_platforms(), project.on_host()]


def local_repos(project: Project) -> list[str]:
    """Return the volumes of the repositories on this machine, and of their sources, at their paths in the containers,
    of all the platforms and the host's.
    """
    return sorted(
        {
            f"{path}:{path}:ro"
            for platform in _with_host(project)
            for repo in platform.repos.values()
            for url in (repo.baseurl.format(arch=platform.arch), repo.source_baseurl)
            if url.startswith("file:///")
            for path in [url.removeprefix("file://").rstrip("/")]
        }
    )


def source_repos(repos: dict[str, Repo]) -> dict[str, str]:
    """Return the disabled repositories of the upstream source packages of `repos`, by file name, for their downloads
    and queries.
    """
    return {
        "xcraft-sources.repo": "".join(
            f"[{name}-source]\nname={name} sources\nbaseurl={repo.source_baseurl}\nenabled=0\ngpgcheck=0\n"
            for name, repo in repos.items()
            if repo.source_baseurl
        )
    }


def _tools_project(project: Project) -> Project:
    """Return the project on the platform of the tools of the image of `project`, which run its root: its own, when the
    host runs it, or else the host's, the root running through qemu.
    """
    return project if project.native else project.on_host()


def _pins(project: Project, kind: str) -> dict[str, Pin]:
    """Return the pinned binary packages of the list `kind` of the lock: of the image, around its root; of its root; or
    of the side image `kind`, but those of the build environment image.
    """
    pins = pinned.pins(project)
    return {name: pins[name] for name in getattr(cached_lock(project), kind).get(project.arch, [])}


def _pins_list(pins: dict[str, Pin]) -> str:
    """Return the file of the `pins` of an image: in it before its packages are installed, and so in its tag, rather
    than in a layer of the cache of podman.
    """
    return "".join(f"{name} {pin.text()}\n" for name, pin in sorted(pins.items()))


def macro_files(project: Project) -> dict[str, str]:
    """Return the texts of the macro_files of xcraft.toml, by path, their last lines ended, or raise when one is
    missing.
    """
    try:
        texts = {path: (project.root / path).read_text() for path in project.config.macro_files}
    except FileNotFoundError as e:
        msg = f"Macro file not found: {e.filename}\nCheck macro_files in xcraft.toml."
        raise RuntimeError(msg) from None
    return {path: text if text.endswith("\n") else f"{text}\n" for path, text in texts.items()}


def _macro_files(project: Project) -> dict[str, str]:
    """Return the files of the macros of the builds, by name, which the image has for its tools too, but
    macros.archives, of the root only.
    """
    macros = project.config.macros
    return {
        "rpmbuild": (BUILDENV / "rpmbuild").read_text(),
        "macros.xcraft": "".join(macro_files(project).values())
        + "".join(f"%{name} {value}\n" for name, value in sorted(macros.items()) if value is not False),
        "undefined.list": "".join(f"{name}\n" for name, value in sorted(macros.items()) if value is False),
    }


def _tools_definition(project: Project) -> tuple[str, dict[str, str], dict[str, str]]:
    """Return the tag of the image of the tools of the platform, with its build args and files: a hash of its
    definition, which pins its packages, so it identifies the image across machines.
    """
    config = project.config
    args = {"BASE_IMAGE": config.base_image, "PACKAGES": " ".join(sorted({*config.packages, *PACKAGES}))}
    files = {
        "Containerfile": (BUILDENV / "Containerfile").read_text(),
        "pinned.repo": pinned.REPO_FILE,
        "pins.list": _pins_list(_pins(project, "image")),
        **_macro_files(project),
    }
    digest = hashlib.sha256(json.dumps([project.platform, args, files], sort_keys=True).encode()).hexdigest()
    return f"{BUILD_IMAGE}:tools-{digest}", args, files


def _image_definition(project: Project) -> tuple[str, dict[str, str], dict[str, str]]:
    """Return the tag of the build environment image of the platform, its root on the image of its tools, with its build
    args and files.
    """
    args = {
        "TOOLS_IMAGE": _tools_definition(_tools_project(project))[0],
        "ROOT_PACKAGES": " ".join(sorted(project.config.packages)),
        "ARCH": project.arch,
    }
    files = {
        "Containerfile": (BUILDENV / "Containerfile.root").read_text(),
        "macros.archives": (BUILDENV / "macros.archives").read_text(),
        "archives.lua": (BUILDENV / "archives.lua").read_text(),
        "pins.list": _pins_list(_pins(project, "root")),
        **_macro_files(project),
    }
    digest = hashlib.sha256(json.dumps([project.platform, args, files], sort_keys=True).encode()).hexdigest()
    return f"{BUILD_IMAGE}:{digest}", args, files


def image_tag(project: Project) -> str:
    """Return the tag of the build environment image, built or not."""
    return _image_definition(project)[0]


def checkout_images(project: Project) -> set[str]:
    """Return the tags of the images of the checkout, built or not: of its platforms and the host, and their side
    images.
    """
    return {
        tag
        for p in _with_host(project)
        for tag in (
            image_tag(p),
            _tools_definition(_tools_project(p))[0],
            *(_side_definition(p, k)[0] for k in SIDE_IMAGES),
        )
    }


def checkout_repositories(project: Project) -> set[str]:
    """Return the repositories of the pinned packages of the checkout: of its platforms and the host, and of their
    images and side images.
    """
    return {
        pinned.ident(pins)
        for p in _with_host(project)
        for pins in (pinned.pins(p), _pins(p, "image"), _pins(p, "root"), *(_pins(p, k) for k in SIDE_IMAGES))
    }


_existing: set[str] = set()


def _exists(tag: str) -> bool:
    """Return whether the image `tag` exists, recording its use once by process, see _record_use()."""
    if tag not in _existing and _record_use(tag):
        _existing.add(tag)
    return tag in _existing


def _record_use(tag: str) -> bool:
    """Record the use of the image `tag` in image-use/<id> of the volume of the pinned packages, which the checkouts of
    the machine share, for xcraft clean to keep it, and return whether it exists. By id, as a tag moves to the images
    built again.
    """
    inspected = process.run(["podman", "image", "inspect", "--format", "{{.Id}}", tag], check=False, capture=True)
    if inspected.returncode:
        return False
    (marker := pinned.volume(pinned.VOLUME) / IMAGE_USE / inspected.stdout.strip()).parent.mkdir(exist_ok=True)
    marker.touch()
    return True


def _dnf_cache(project: Project) -> str:
    return "xcraft-dnf-" + re.sub(r"[^a-z0-9]+", "-", project.platform)


def _own_metadata(url: str, cache: str = "/var/cache/dnf") -> list[str]:
    """Return the options of podman run for a container not to share the metadata of the repository of the pinned
    packages at `url`: dnf would keep those another container read in the last second, of other pins, even with
    metadata_expire=0.
    """
    directory = f"{cache}/{pinned.REPO_ID}-{hashlib.sha256(url.encode()).hexdigest()[:16]}"
    return ["--tmpfs", f"{directory}:notmpcopyup"]  # not a copy of the one of the cache, with the dates of now


def kill(container: str) -> None:
    """Kill `container` and remove it at once, if it runs."""
    # bash, the init process of the container, ignores the signals stopping podman: killed, and removed at once,
    # not later by --rm, as another container of the same name may follow
    process.run(["podman", "rm", "--force", "--time", "0", container], check=False, capture=True)


def _run_logged(cmd: list[str], log: Path, on_line: Callable[[str], None] | None, container: str | None) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    with (
        log.open("w", buffering=1) as f,  # line buffered, for xcraft log --follow
        process.popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc,
    ):
        out = proc.stdout
        assert out  # noqa: S101, piped
        # in parts of the longest lines, not to keep in memory those never ending
        for line in iter(lambda: out.readline(_LINE), ""):
            f.write(line)
            if f.tell() > MAX_LOG_SIZE:
                # before leaving the block, which waits for podman
                kill(container) if container else proc.kill()
                msg = f"its log got larger than {MAX_LOG_SIZE // 2**20} MiB, so it was stopped: see {log}"
                raise ContainerError(msg)
            if on_line:
                on_line(line)
    return proc.wait()


def _podman_build(
    project: Project,
    step: str,
    tag: str,
    files: dict[str, str],
    args: dict[str, str],
    *,
    show: str,
    repository: Path,
    tools: dict[str, Tool] | None = None,
) -> None:
    """Build the image `tag` from `files`, the static binaries of `tools` and the build `args`, with the `repository` of
    the pinned packages on /pinned.
    """
    with project.tmp_dir(step) as context:
        for name, content in files.items():
            (context / name).write_text(content)
        for name, tool in (tools or {}).items():
            _extract_tool(name, tool, context)
        # the build reads the dnf cache through an overlay, so it changes nothing there: its metadata, which the
        # containers loaded, is slow to load again under emulation
        cache = pinned.volume(_dnf_cache(project))
        cmd = [
            "podman", "build", "--platform", _tools_project(project).platform, "--security-opt", "label=disable",
            "--network", "none",  # only the pinned packages, checked, whatever URLs their metadata has
            "--label", IMAGE_LABEL, "--volume", f"{cache}:/var/cache/dnf:O", "--volume", f"{repository}:/pinned:ro",
            *(arg for name, value in args.items() for arg in ("--build-arg", f"{name}={value}")),
            "--tag", tag, str(context),
        ]  # fmt: skip
        log = project.state / f"logs/_{step}.log"
        with activity(f"building {show}") as on_line:
            if _run_logged(cmd, log, on_line, None):
                msg = f"Building {show} failed. See {log}{_tail(log)}"
                raise ContainerError(msg)
        _record_use(tag)


def run_container(
    project: Project,
    script: str,
    *,
    container: str,
    volumes: list[str],
    network: bool = False,
    log: Path | None = None,
    on_line: Callable[[str], None] | None = None,
    image: str = "",
    install: bool = False,
    options: Sequence[str] = (),
) -> None:
    """Run a bash script with the build environment mounted at /xcraft and, with `install`, the pins at /pinned.
    Specs and hooks run offline by default. Without a log, inherit the terminal. Stop the container on interruption
    or when the log exceeds MAX_LOG_SIZE. See _own_metadata() for the exception to sharing the dnf cache.
    """
    image = image or built_image(project)
    volumes = [*volumes, f"{BUILDENV}:/xcraft:ro", *([f"{pinned.repository(project)}:/pinned:ro"] if install else [])]
    cmd = [
        # replacing a container of a killed xcraft
        "podman", "run", "--rm", "--replace", "--name", container, "--platform", _tools_project(project).platform,
        "--userns=keep-id:uid=1000,gid=1000", "--security-opt", "label=disable",
        *([] if network else ["--network", "none"]),
        # a terminal for a terminal only: the end of commands given otherwise ends the shell
        *(["--interactive", *(["--tty"] if sys.stdin.isatty() else [])] if log is None else []),
        *(arg for volume in [f"{_dnf_cache(project)}:/var/cache/dnf", *volumes] for arg in ("--volume", volume)),
        *_own_metadata(pinned.URL), *options,
        image, "bash", "-c", script,
    ]  # fmt: skip
    try:
        returncode = (
            process.run(cmd, check=False).returncode if log is None else _run_logged(cmd, log, on_line, container)
        )
    except BaseException:
        kill(container)
        raise
    if returncode:
        msg = "failed" + (f", see {log}" if log else "")
        raise ContainerError(msg)


def run(
    project: Project,
    step: str,
    script: str,
    *,
    volumes: Sequence[str] = (),
    show: str = "",
    on_line: Callable[[str], None] | None = None,
    image: str = "",
    install: bool = False,
    options: Sequence[str] = (),
) -> None:
    """Run a bash `script` for the `step` in a container, logged in .xcraft/logs/_<step>.log, showing `show` with the
    last line of the log, or giving the lines to `on_line`, see run_container().
    """
    log = project.state / f"logs/_{step}.log"
    with activity(show) if show else nullcontext(on_line) as progress:
        try:
            run_container(
                project,
                script,
                container=f"xcraft-{step}-{own_id()}",
                volumes=list(volumes),
                log=log,
                on_line=progress,
                image=image,
                install=install,
                options=options,
            )
        except ContainerError as e:
            msg = f"{show or step}: {e}{_tail(log)}"
            raise ContainerError(msg) from None


def image_packages(project: Project, image: str, root: str = "/") -> dict[str, Locked]:
    """Return the upstream packages installed in `image`, or in its `root`, of the architecture of the platform."""
    with project.tmp_dir("record") as work:
        run(
            project,
            "record",
            f"{DNF_LOCK} python3 /xcraft/record.py /work/record.json {root} {project.arch}",
            volumes=[f"{work}:/work"],
            show="recording the packages of the image",
            image=image,
        )
        installed = json.loads((work / "record.json").read_text())["installed"]
        return {name: Locked.model_validate(p) for name, p in installed.items()}


def _build_image(project: Project, kind: str, tag: str, args: dict[str, str], files: dict[str, str]) -> None:
    """Build the image `tag` of the `kind`, "image" for the tools of the platform or "root" for its root, and check that
    it has the packages resolved for it. It has a temporary tag until then, so it is never used unchecked, even when
    this command is killed.
    """
    pins = _pins(project, kind)
    unchecked = f"{tag}-{os.getpid()}"
    _podman_build(
        project,
        kind,
        unchecked,
        files,
        args,
        show=f"the build environment {kind}",
        repository=pinned.repository(project, pins),  # its own only
    )
    try:
        resolved = {f"{n}-{p.evr}.{p.arch}" for n, p in pins.items()}
        installed = image_packages(project, unchecked, ROOT if kind == "root" else "/")
        if differences := changes(resolved, {f"{n}-{p.evr}.{p.arch}" for n, p in installed.items()}):
            msg = f"the build environment {kind} doesn't have the packages resolved for it: {', '.join(differences)}"
            raise ContainerError(msg)
        process.run(["podman", "tag", unchecked, tag], capture=True)
    finally:  # only the tag once tagged `tag`, the image otherwise
        process.run(["podman", "rmi", unchecked], capture=True, check=False)


def built_image(project: Project) -> str:
    """Return the tag of the build environment image, built if needed, and removed when it misses the packages resolved
    for it. Its packages must be locked: see resolution.prepare().
    """
    if not project.native and (problem := host.emulation_problem(project.arch)):
        raise ContainerError(problem)
    tag = (definition := _image_definition(project))[0]
    if _exists(tag):
        return tag
    try:
        with project.exclusive():
            tools = _tools_project(project)
            tools_definition = _tools_definition(tools)
            if not _exists(tools_definition[0]):
                _build_image(tools, "image", *tools_definition)
            if not _exists(tag):
                _build_image(project, "root", *definition)
            return tag
    except ProjectLockedError:
        msg = (
            "another xcraft command is building or changing this project, so the build environment image can't be "
            "built yet: run again once that command is done"
        )
        raise ProjectLockedError(msg) from None


def run_dnf(
    project: Project,
    step: str,
    args: str,
    *,
    volumes: list[str] | None = None,
    show: str,
    repos: dict[str, str] | None = None,
) -> None:
    """Run dnf with `args` natively in the build environment image of the host, which has the plugins of dnf, unlike the
    base image, for the platform of `project`: with its pinned packages, the other `repos`, and its dnf cache.
    """
    cache = "/var/cache/dnf-emulated"  # the cache of the platform of `project`, besides the host's
    with project.tmp_dir(f"{step}-dnf") as work:
        (work / "repos").mkdir()
        # the host's is on /pinned
        url = "file:///platform-pinned"
        for name, text in {"pinned.repo": pinned.REPO_FILE.replace(pinned.URL, url), **(repos or {})}.items():
            (work / "repos" / name).write_text(text)
        run(
            project.on_host(),
            step,
            f"sudo flock {cache}/.xcraft.lock dnf -q {args} --forcearch={project.arch} --setopt=reposdir=/work/repos"
            f" --setopt=cachedir={cache} --setopt=system_cachedir={cache}",
            volumes=[
                f"{_dnf_cache(project)}:{cache}",
                f"{work}:/work:ro",
                f"{pinned.repository(project)}:/platform-pinned:ro",
                *(volumes or []),
            ],
            show=show,
            options=_own_metadata(url, cache),
        )


def base_image(project: Project) -> str:
    """Return the id of the base image of the platform, pulled if needed."""
    ref = project.config.base_image
    cache = project.state / "cache/base" / hashlib.sha256(f"{ref} {project.platform}".encode()).hexdigest()
    if cache.exists() and _exists(image := cache.read_text()):
        return image
    try:
        with activity(f"pulling the base image of {project.arch}"):
            image = process.run(["podman", "pull", "-q", "--platform", project.platform, ref], capture=True).stdout
            image = image.split()[-1]
    except subprocess.CalledProcessError:
        # dropped by its registry, or the registry down: from our copy, see xcraft push image
        if not (image := image_copy.restored_image(project)):
            raise
        warn(f"the base image of {project.arch} is pulled from the copy of the remote storage, not from its registry")
    cache.parent.mkdir(parents=True, exist_ok=True)
    write_atomically(cache, image)
    return image


def base_packages(project: Project) -> list[str]:
    """Return the packages of the base image of the platform, read natively."""
    image = base_image(project)
    cache = project.state / "cache/base" / f"{hashlib.sha256(image.encode()).hexdigest()}.json"
    if not cache.exists():
        native = project.on_host()
        mount = f"type=image,source={image},target=/base"
        cmd = ["podman", "run", "--rm", "--platform", native.platform, "--mount", mount, base_image(native)]
        names = process.run([*cmd, "rpm", "--root", "/base", "-qa", "--qf", "%{NAME}\\n"], capture=True).stdout.split()
        write_atomically(cache, json.dumps(sorted(set(names) - {"gpg-pubkey"})))
    return TypeAdapter(list[str]).validate_json(cache.read_bytes())


def run_natively(
    project: Project,
    step: str,
    args: list[str],
    *,
    volumes: list[str],
    show: str,
    repos: dict[str, str] | None = None,
    quiet: bool = False,
) -> None:
    """Run `args` as root in the base image of the host, for the platform of `project`, with its repositories, the
    upstream copies of the storages, the other `repos` and its dnf cache. dnf gets the architecture of the platform with
    --forcearch, or the substitutions of its API.
    """
    from xcraft.buildenv import upstream_copy  # noqa: PLC0415, which runs containers

    native, log = project.on_host(), project.state / f"logs/_{step}.log"
    container = f"xcraft-{step}-{own_id()}"
    with project.tmp_dir(f"{step}-repos") as directory:
        (directory / "upstream.repo").write_text(repo_file(project))
        # for the resolution and the pin downloads, not in the image: the storage is not an input of the builds
        (directory / "xcraft-upstream.repo").write_text(upstream_copy.repo_file(project))
        for name, text in (repos or {}).items():
            (directory / name).write_text(text)
        # older than their cached metadata: dnf expires it otherwise, see check_config_file_age, and downloads the
        # repomd.xml of all the repositories again; their caches are by URL
        for path in directory.iterdir():
            os.utime(path, (0, 0))
        mounts = [
            f"{_dnf_cache(project)}:/var/cache/dnf", f"{BUILDENV}:/xcraft:ro", f"{directory}:/etc/yum.repos.d:ro"
        ]  # fmt: skip
        mounts += local_repos(project)
        cmd = [
            "podman", "run", "--rm", "--replace", "--name", container, "--platform", native.platform,
            "--security-opt", "label=disable", *(a for v in [*mounts, *volumes] for a in ("--volume", v)),
            base_image(native), "flock", "/var/cache/dnf/.xcraft.lock", *args,
        ]  # fmt: skip
        # quiet, for those run at the same time, under one activity: one only shows at a time
        with nullcontext(lambda _: None) if quiet else activity(show) as on_line:
            try:
                failed = _run_logged(cmd, log, on_line, container)
            except BaseException:
                kill(container)
                raise
        if failed:
            msg = f"{show} failed. See {log}{_tail(log)}"
            raise ContainerError(msg)


def side_name(kind: str) -> str:
    """Return the name of the side images `kind`, tagged by what they are made of."""
    return f"localhost/xcraft-{kind}"


def _side_definition(project: Project, kind: str) -> tuple[str, dict[str, str]]:
    """Return the tag of the side image `kind` and its files, from those of the build environment."""
    tools = _tools(kind)
    checks = sorted(p for p in RPMLINT_CHECKS.iterdir() if p.suffix in (".py", ".toml")) if kind == "lint" else []
    # rpmlint's checks in its package, their descriptions in its descriptions
    install = (
        "RUN d=$(python3 -c 'import os, rpmlint; print(os.path.dirname(rpmlint.__file__))')"
        ' && mv /tmp/xcraft/*.py "$d/checks/" && mv /tmp/xcraft/*.toml "$d/descriptions/"\n'
    )
    containerfile = (
        # the pins first, as in the Containerfile of the build environment image
        f"FROM {image_tag(project)}\nUSER root\nCOPY pins.list /etc/xcraft/{kind}.list\n"
        f"RUN dnf -y --disablerepo='*' --enablerepo={pinned.REPO_ID} --setopt=install_weak_deps=False install"
        f" {' '.join(SIDE_IMAGES[kind])} && dnf clean all\n"
        + (f"COPY {' '.join(tools)} /usr/local/bin/\n" if tools else "")
        + (f"COPY {' '.join(p.name for p in checks)} /tmp/xcraft/\n{install}" if checks else "")
        + "USER builder\n"
    )
    files = {"Containerfile": containerfile, "pins.list": _pins_list(_pins(project, kind))}
    files |= {p.name: p.read_text() for p in checks}
    sums = {name: tool.sha256 for name, tool in tools.items()}
    digest = hashlib.sha256(json.dumps([files, sums], sort_keys=True).encode()).hexdigest()[:16]
    return f"{side_name(kind)}:{digest}", files


def side_image(project: Project, kind: str) -> str:
    """Return the tag of the side image `kind`, the build environment's with its packages, built if needed: apart from
    it, not to change it, nor the cache keys with it.
    """
    built_image(project)
    tag, files = _side_definition(project, kind)
    if not _exists(tag):
        _podman_build(
            project, f"{kind}-image", tag, files, {}, show=f"the {kind} image",
            repository=pinned.repository(project, _pins(project, kind)), tools=_tools(kind),
        )  # fmt: skip
    return tag
