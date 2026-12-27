"""The tests, with the project they copy: project/, its xcraft.toml and packages."""

from __future__ import annotations

import difflib
import hashlib
import http.server
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import tomllib
import urllib.request
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from xcraft.__main__ import app
from xcraft.buildenv import container
from xcraft.buildenv.resolution import Resolved
from xcraft.builds import buildid
from xcraft.builds.cache import signed_build_dir, write_build_manifest
from xcraft.distribution.iso import Image, cached_iso, iso_key
from xcraft.packages import Binary, Package
from xcraft.process import sha256_of
from xcraft.project import Config, Project
from xcraft.signing import KEY_FILE, Signer, release_signer

if TYPE_CHECKING:
    from collections.abc import Generator

PROJECT = Path(__file__).parent / "project"
UPSTREAM = Path(__file__).parent / "upstream"
TOYS = (
    UPSTREAM / "repos" / hashlib.sha256(b"".join(f.read_bytes() for f in sorted(UPSTREAM.glob("*.*")))).hexdigest()[:16]
)
"""The repository of the upstream packages of the tests, by architecture, made by build.sh from their specs: see
conftest.py."""
TOML = (PROJECT / "xcraft.toml").read_text().replace("@TOYS@", str(TOYS))
# the platform of the host, which the tests build for, natively, like x86_64_v2 on x86_64: none on the others, whose
# tests are skipped, see conftest.py
PLATFORM, ARCH = {"x86_64": ("linux/amd64/v2", "x86_64_v2"), "aarch64": ("linux/arm64", "aarch64")}.get(
    os.uname().machine, ("", "")
)
needs_gpg = pytest.mark.skipif(not shutil.which("gpg"), reason="needs gpg")
needs_git_lfs = pytest.mark.skipif(not shutil.which("git-lfs"), reason="needs git-lfs")


def free_port() -> int:
    """Return a port no process listens on now, of the local addresses."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# the Garage server of the remote storage, see conftest.py: one for each worker of pytest-xdist, of each session, with
# its name and ports: those of another session running meanwhile, which replaced the server of the same name, made its
# tests fail, the key they write with gone
GARAGE = f"xcraft-test-garage-{os.getpid()}"
S3_PORT, WEB_PORT = free_port(), free_port()
WEB = f"http://xcraft.web.garage.localhost:{WEB_PORT}"
REMOTE = (
    # only the host's: publish fetches the builds of the others
    TOML.replace('platforms = ["linux/amd64/v2", "linux/arm64"]', f'platforms = ["{PLATFORM}"]')
    + f'[remote.main]\nurl = "{WEB}"\ns3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "xcraft"\n'
    + f'[remote.dev]\nurl = "http://xcraft-dev.web.garage.localhost:{WEB_PORT}"\n'
    + f's3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "xcraft-dev"\n'
    # not the build repository, with the hundreds of source packages of their build environment to download
    '[publish]\nrelease = "9.0"\nbuild = false\n'
)
"""The configuration of the tests with the remote storage: storage_root(), in conftest.py, gives each test its own,
with its stage, STAGE, and the key of its builds, in the REMOTE and STAGE of its module."""
STAGE = ""


def config() -> Config:
    """Return the configuration of the test project."""
    return Config.model_validate(tomllib.loads(TOML))


def copy_project(dest: Path, template: Path = PROJECT) -> None:
    """Copy the project to `dest`: the `template` of the build_environment fixture has its lock and what xcraft
    resolved for it.
    """

    def ignored(directory: str, names: list[str]) -> list[str]:
        kept = {
            ".xcraft": ["cache"],
            ".xcraft/cache": ["base", "checks", "keys", "resolved", "specs"],
        }.get(Path(directory).relative_to(template).as_posix())
        return [name for name in names if kept is not None and name not in kept]

    shutil.copytree(template, dest, ignore=ignored)
    (dest / "xcraft.toml").write_text(TOML)


def ours(project: Project, monkeypatch: pytest.MonkeyPatch, deps: dict[str, set[str]]) -> None:
    """Give `project` packages of ours, as parsed, built against `deps`: each one with a binary package of its name,
    which those built against it require, in an image without packages of ours.
    """
    project.parsed = {
        name: Package(
            name=name,
            buildrequires=sorted(needed),
            binaries=[Binary(name=name, evr="1-1", arch="noarch", provides=[], requires=[])],
        )
        for name, needed in deps.items()
    }
    project.refresh()
    monkeypatch.setattr("xcraft.buildenv.resolution.resolve_image", lambda _: Resolved())


runner = CliRunner()


def xcraft(*args: str) -> tuple[int, str]:
    """Run xcraft, returning its exit code and output, including the error main() would show."""
    result = runner.invoke(app, list(args))
    error = result.exception if result.exception and not isinstance(result.exception, SystemExit) else ""
    return result.exit_code, f"{result.output}{error}"


def streams(*args: str) -> tuple[int, str, str]:
    """Run xcraft, returning its exit code, its results on stdout, and its messages on stderr, apart."""
    result = runner.invoke(app, list(args))
    return result.exit_code, result.stdout, result.stderr


def results(output: str) -> list[str]:
    """Return the lines of the results of a build, without its errors, warnings and durations."""
    shown = [line for line in output.splitlines() if line.startswith(("✓", "✗", "-", "↓")) or line[:1].isdigit()]
    return [re.sub(r",? in \d.*", "", line) for line in shown]


def write_spec(
    root: Path, name: str, requires: str = "", files: str = "/usr/share/doc/%{name}", *, tags: str = ""
) -> None:
    """Write a minimal noarch package installing `files`, with the BuildRequires `requires` and the other `tags`."""
    (root / "base" / name).mkdir()
    (root / "base" / name / f"{name}.spec").write_text(
        f"Name: {name}\nVersion: 1.0\nRelease: 1%{{?dist}}\nSummary: test\nLicense: MIT\nBuildArch: noarch\n"
        + (f"BuildRequires: {requires}\n" if requires else "")
        + (f"{tags}\n" if tags else "")
        + f"%description\ntest\n%install\nmkdir -p %{{buildroot}}{files.rsplit('/', 1)[0]}\n"
        + f"touch %{{buildroot}}{files}\n%files\n{files}\n"
    )


def jj_conflict(base: str, ours: str, theirs: str) -> str:
    """Return the conflict of the whole of `ours` and `theirs`, as jj marks it by default: a diff from the base."""
    diff = (
        f"{line[0]}{line[2:]}" for line in difflib.ndiff(base.splitlines(keepends=True), ours.splitlines(keepends=True))
    )
    return (
        f"<<<<<<< conflict 1 of 1\n%%%%%%% diff from: base\n\\\\\\\\\\\\\\        to: side #1\n"
        f"{''.join(line for line in diff if not line.startswith('?'))}"
        f"+++++++ side #2\n{theirs}>>>>>>> conflict 1 of 1 ends\n"
    )


def add_tag(root: Path, tag: str, name: str = "trivial") -> None:
    """Add `tag`, like "BuildRequires: bc", to the noarch package `name`."""
    spec = root / f"base/{name}/{name}.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch\n", f"BuildArch: noarch\n{tag}\n"))


def needs_toyrun(root: Path) -> None:
    """Make trivial need /usr/bin/toyrun, by its script, which rpm finds after its build: provided upstream by
    toyrun-bin.
    """
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text().replace(
            "%files\n",
            "mkdir -p %{buildroot}/usr/bin\nprintf '#!/usr/bin/toyrun\\n' > %{buildroot}/usr/bin/trivial\n"
            "chmod 0755 %{buildroot}/usr/bin/trivial\n%files\n/usr/bin/trivial\n",
        )
    )


def needs_xtool(root: Path) -> None:
    """Make trivial need /usr/bin/xtool, by its script, which rpm finds after its build: provided by xtool only, of
    ours, which is added.
    """
    needs_toyrun(root)
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("/usr/bin/toyrun", "/usr/bin/xtool"))
    write_spec(root, "xtool", files="/usr/bin/xtool", tags="Provides: /usr/bin/xtool")


def toypayloads(tmp_path: Path, needs: dict[str, bool]) -> Path:
    """Return the directory of a repository of toypayload-1-1.noarch by payload of `needs`, of the same name, version
    and architecture, but other contents, which requires toyrun when `needs` tells: built reproducibly, so that the
    images pinning them are the same from a run to the next, rather than new ones.
    """
    (specs := tmp_path / "specs").mkdir()
    (specs / "toypayload.spec").write_text(
        "Name: toypayload\nVersion: 1\nRelease: 1\nSummary: test\nLicense: MIT\nBuildArch: noarch\n"
        "%if %{needs}\nRequires: toyrun\n%endif\n%description\ntest\n"
        "%install\nmkdir -p %{buildroot}/usr/share\necho %{payload} > %{buildroot}/usr/share/toypayload\n"
        "%files\n/usr/share/toypayload\n"
    )
    (rpms := tmp_path / "rpms").mkdir()
    reproducible = " ".join(
        f"--define '{m}'"
        for m in ("_buildhost xcraft", "use_source_date_epoch_as_buildtime 1", "clamp_mtime_to_source_date_epoch 1")
    )
    # in the build environment, which has rpmbuild and createrepo_c
    container.run(
        Project.find(), "payloads",
        " && ".join(
            f"SOURCE_DATE_EPOCH=0 rpmbuild -bb {reproducible} --define '_topdir /tmp/{payload}'"
            f" --define '_rpmdir /out/{payload}' --define 'payload {payload}' --define 'needs {int(needs[payload])}'"
            f" /specs/toypayload.spec && createrepo_c -q /out/{payload}"
            for payload in needs
        ),
        volumes=[f"{specs}:/specs:ro", f"{rpms}:/out"],
    )  # fmt: skip
    return rpms


def edit(root: Path, line: str, *, name: str = "trivial", top: bool = True) -> None:
    """Change the spec of `name` by a comment `line`, at its top or its end."""
    spec = root / f"base/{name}/{name}.spec"
    spec.write_text(f"# {line}\n{spec.read_text()}" if top else f"{spec.read_text()}# {line}\n")


def git(repo: Path, *args: str, input: str | None = None) -> str:  # noqa: A002, like subprocess.run
    """Run git in `repo`, as a test user, and return its output, stripped: CalledProcessError if it fails."""
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        input=input,
    ).stdout.strip()


def commit_base(root: Path, branch: str = "master", *, fetched: bool = False) -> None:
    """Make `root` a git repository, whose main branch, `branch`, has the build IDs. With `fetched`, origin has it too,
    as last fetched, which makes its history public for the commands writing to the public storages.
    """
    git(root, "init", "-q", "-b", branch)
    buildid.update(Project.find())
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    if fetched:
        git(root, "update-ref", f"refs/remotes/origin/{branch}", branch)


def garage(*args: str) -> str:
    """Run the command of the Garage server of the remote storage, and return its output."""
    return subprocess.run(
        ["podman", "exec", GARAGE, "/garage", *args], check=True, capture_output=True, text=True
    ).stdout


def new_bucket(name: str, *, public: bool = True) -> str:
    """Create a bucket of the Garage server, its name starting with `name`, for a test alone; return its name."""
    garage("bucket", "create", bucket := f"xcraft-{name}-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    if public:
        garage("bucket", "website", "--allow", bucket)
    return bucket


@contextmanager
def served(handler: type[http.server.BaseHTTPRequestHandler], **options: Path) -> Generator[str]:
    """Serve HTTP requests with `handler` on a free port, without log, and return the URL of the server."""
    quiet = type("Quiet", (handler,), {"log_message": lambda *_: None})
    with http.server.ThreadingHTTPServer(("localhost", 0), partial(quiet, **options)) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://localhost:{server.server_port}"
        finally:
            server.shutdown()


def page(directory: str) -> str:
    """Return the page of a directory of the storage, through its public endpoint."""
    with urllib.request.urlopen(f"{WEB}/{directory}") as response:  # noqa: S310, the test garage
        assert response.headers["Content-Type"].startswith("text/html")
        assert response.headers["Cache-Control"] == "no-cache"
        return str(response.read(), "utf-8")


def unsigned(remote: str) -> str:
    """Return the configuration `remote` of the tests, without the [sign] section of the key of their builds."""
    return re.sub(r"\[sign\]\n.*?(?=\[remote.main\])", "", remote, flags=re.DOTALL)


def cache_image(
    project: Project, image: Path, *, signer: Signer | None = None, netinstall: bool = False, keep: bool = False
) -> Path:
    """Seed a cached image to exercise lookups and transfers independently of distribution assembly, with its detached
    signature by `signer`: of dev mode with `keep`, like those of xcraft iso without --final.
    """
    tree = cached_iso(project, iso_key(project, netinstall=netinstall, volid=None, signer=signer, keep=keep))
    tree.mkdir(parents=True)
    shutil.copy2(image, tree / "image.iso")
    (tree / "image.json").write_text(Image(sha256=sha256_of(image)).model_dump_json())
    if signer:
        signer.sign_file(tree / "image.iso")
    return tree


def pushed_iso(project: Project, tmp_path: Path) -> tuple[Signer, Path, Path]:
    """Push the ISO of a cached image, signed with the key of the builds of the storage, like those of CI, see
    storage_root(), and return that key, the image, and the tree of its cache.
    """
    signer = release_signer(project)
    assert signer
    image = tmp_path / "test.iso"
    image.write_bytes(secrets.token_bytes(2048))
    tree = cache_image(project, image, signer=signer)
    code, output = xcraft("push", "isos")
    assert code == 0, output
    assert "1 ISOs pushed" in output
    return signer, image, tree


def cache_build(project: Project, name: str, key: str, signer: Signer, rpms: tuple[str, ...] = ()) -> Path:
    """Write the cached build of `name` with `key` signed by `signer`, with the empty packages `rpms`, by path in it,
    and its manifest, and return it.
    """
    build = signed_build_dir(project, signer.key, name, key)
    for rpm in rpms:
        (build / rpm).parent.mkdir(parents=True, exist_ok=True)
        (build / rpm).touch()
    build.mkdir(parents=True, exist_ok=True)
    (build / KEY_FILE).write_text(signer.public_key())
    write_build_manifest(project, name, key, build, signer)
    return build


def update() -> dict[str, int | str]:
    """Update the build IDs, and return their numbers, like 2, or "1.1" for maintenance ones."""
    project = Project.find()
    buildid.update(project)
    return {name: i.build for name, i in buildid.read(project).items()}


def locked() -> None:
    """Check the build IDs as CI does, with --locked."""
    project = Project.find()
    project.frozen = True
    buildid.update(project)


def undeclare(root: Path) -> None:
    """Remove the line xcraft.toml declares, like a merge of a maintenance branch into master must."""
    config = root / "xcraft.toml"
    config.write_text(re.sub(r"^(preview|maintenance|embargo) = .*\n", "", config.read_text(), flags=re.MULTILINE))
