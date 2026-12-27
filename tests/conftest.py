"""The fixtures of all the tests."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests import (
    ARCH,
    GARAGE,
    PROJECT,
    REMOTE,
    S3_PORT,
    TOML,
    TOYS,
    UPSTREAM,
    WEB_PORT,
    config,
    copy_project,
    garage,
    shared,
)
from xcraft import process, signing
from xcraft.buildenv import container, pinned, resolution
from xcraft.buildenv.container import built_image, run_natively
from xcraft.builds.cache import cache_keys
from xcraft.project import Project, write_atomically
from xcraft.signing import Signer

if TYPE_CHECKING:
    from collections.abc import Iterator

    from xdist.workermanage import WorkerController

# nor what its shell, or the CI, sets for xcraft and its output
for name in ("CI", "GITHUB_ACTIONS", *(n for n in os.environ if re.match(r"XCRAFT_(?!TEST_)", n))):
    os.environ.pop(name, None)
os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"  # never the developer's
os.environ["XCRAFT_BUILDERS"] = "x86_64_v2=,aarch64="  # nor its builders, see xcraft.machines.builders.builders()
# nor its images and pinned repositories, which xcraft clean would remove, see xcraft.commands.clean.SHARED
os.environ["XCRAFT_CLEAN_SHARED"] = "0"
# nor its git configuration: only a user, for the commits xcraft makes, like those of xcraft branch
os.environ["GIT_CONFIG_GLOBAL"] = str(Path(__file__).parent / "gitconfig")
os.environ["JJ_CONFIG"] = str(Path(__file__).parent / "jjconfig.toml")


PODMAN = Path(__file__).parent / "podman"
"""The data of podman of the tests, see pytest_configure(): podman unshare rm -rf tests/podman removes it."""
collect_ignore = ["podman", "resolutions"]


def pytest_configure(config: pytest.Config) -> None:
    """Give the tests, and the xcraft they run, a storage of podman of their own, in PODMAN: they do not reach the
    images, volumes and containers of the user. The containers and volumes are recorded in memory: podman syncs these
    records to the disk otherwise, several times by container, which waits for all the writes of the tests.
    """
    if hasattr(config, "workerinput") or not shutil.which("podman"):  # the workers inherit it
        return
    PODMAN.mkdir(exist_ok=True)
    (PODMAN / ".gitignore").write_text("*\n")  # for jj, which snapshots what the .gitignore of a revision misses
    # by checkout, as podman refuses the one of another storage
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    run = runtime / f"xcraft-tests-{hashlib.sha256(str(PODMAN).encode()).hexdigest()[:8]}"
    (PODMAN / "storage.conf").write_text(
        f'[storage]\ndriver = "overlay"\ngraphroot = "{PODMAN}/storage"\nrunroot = "{run}"\ntransient_store = true\n'
    )
    os.environ["CONTAINERS_STORAGE_CONF"] = str(PODMAN / "storage.conf")


def _build_toys(root: Path) -> None:
    """Build the upstream packages of the tests into their repository, TOYS, unless it is there already, in the base
    image of the host, with the repositories of the project but theirs, in `root`.
    """
    if TOYS.exists():
        return
    config_ = config()
    del config_.repos["toys"]
    project = Project(root, config_).on_host()
    work = TOYS.with_name(f".{TOYS.name}-{os.getpid()}")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    run_natively(
        project,
        "toys",
        ["bash", "-e", "/specs/build.sh"],
        volumes=[f"{UPSTREAM}:/specs:ro", f"{work}:/out"],
        show="the toys",
    )
    (work / "repo").rename(TOYS)
    shutil.rmtree(work)
    for old in TOYS.parent.glob("[!.]*"):  # of older specs
        if old != TOYS:
            shutil.rmtree(old)


def _running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # of another user
        pass
    return True


def pytest_sessionstart(session: pytest.Session) -> None:
    """Remove the volumes of the tests, xcraft-<name>-test-<pid>[-<id>], of the processes not running anymore, which
    ended without removing them, like killed ones: from their directories, as podman forgets the volumes at a reboot.
    Remove the images xcraft built more than 14 days ago too, as each change of what they are made of leaves others: the
    tests build again those they still need.
    """
    if not shutil.which("podman"):
        return
    if not hasattr(session.config, "workerinput"):  # before the workers start, which may use them
        # by label, as the images pulled have the date they were published
        old = ["--filter", f"label={container.IMAGE_LABEL}", "--filter", "until=336h"]
        process.run(["podman", "image", "prune", "--all", "--force", *old], check=False, capture=True)
    if ended := [
        v
        for v in (PODMAN / "storage/volumes").glob("*")
        if (m := re.fullmatch(r"xcraft-.+-test-(\d+)(-.+)?", v.name)) and not _running(int(m[1]))
    ]:
        process.run(["podman", "volume", "rm", "--force", *(v.name for v in ended)], check=False, capture=True)
        process.run(["podman", "unshare", "rm", "-rf", *map(str, ended)], check=False, capture=True)


def _ended(run: Path, home: Path) -> bool:
    """Return whether the session of the temporary directory `run` of pytest ended without stopping the gpg agent of
    `home`: pytest removed it since, or the session was killed, leaving the lock naming its process.
    """
    lock = run / ".lock"
    with contextlib.suppress(OSError, ValueError):
        return not home.exists() or not _running(int(lock.read_text()))
    return not home.exists()


@pytest.fixture(autouse=True)
def no_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the branch the CI running the tests builds, or pushes, and the commit before the push, which xcraft takes
    for those of the test project, see branches.destination() and branches.numbered_from().
    """
    for name in (
        "GITHUB_BASE_REF",
        "GITHUB_REF_NAME",
        "GITHUB_REF_TYPE",
        "GITHUB_SHA",
        "PRE_COMMIT_REMOTE_BRANCH",
        "PRE_COMMIT_TO_REF",
        "XCRAFT_PREVIOUS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_leftover_keyring() -> None:
    """Forget the developer's keyrings that the previous test used without a command, whose agents the first command of
    this one would stop, like through its mocks.
    """
    signing.stop_agents()


@pytest.fixture(scope="session", autouse=True)
def stop_gpg_agents(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Stop at the end the gpg agents of the keyrings of the tests, in the temporary directory of the session, which gpg
    starts and leaves running, and those of earlier sessions killed before stopping them, see _ended(), but with
    --basetemp.
    """
    yield
    if not shutil.which("gpgconf"):
        return
    base = tmp_path_factory.getbasetemp()
    root = next((p for p in base.parents if p.name.startswith("pytest-of-")), None)
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            args = cmdline.read_bytes().decode(errors="replace").split("\0")
        except OSError:  # ended
            continue
        if Path(args[0]).name == "gpg-agent" and "--homedir" in args[:-1]:
            home = Path(args[args.index("--homedir") + 1])
            if home.is_relative_to(base):
                process.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], check=False, capture=True)
            elif root and home.is_relative_to(root) and _ended(root / home.relative_to(root).parts[0], home):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(cmdline.parent.name), signal.SIGTERM)


KEPT = Path(os.environ.get("XCRAFT_TEST_RESOLUTIONS", Path(__file__).parent / "resolutions"))
"""What the tests share, of all the sessions, which CI keeps what was used of."""
DURATIONS = KEPT / "durations.json"
"""The seconds each test took last."""


_measured: defaultdict[str, float] = defaultdict(float)


def _durations() -> dict[str, float]:
    return dict(json.loads(DURATIONS.read_text())) if DURATIONS.exists() else {}


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: WorkerController) -> None:
    """Give the workers the durations of the tests in the last sessions, for the longest ones to run first: one starting
    last would leave the other workers idle. From here, as all the workers must order the tests the same.
    """
    node.workerinput["durations"] = _durations()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Add up the durations of the setup, the call and the teardown of the test."""
    _measured[report.nodeid] += report.duration


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Record the durations of the tests, but in the workers."""
    if not hasattr(session.config, "workerinput"):
        DURATIONS.parent.mkdir(exist_ok=True)
        write_atomically(DURATIONS, json.dumps(_durations() | _measured, indent=0))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark the tests in the build environment as needing podman, and skip those needing it without it, or all of them
    on an architecture the test project does not build for; keep those of the shard $XCRAFT_TEST_SHARD only, like 1/2
    for every other test, for the jobs of CI to share them.
    """
    if shard := os.environ.get("XCRAFT_TEST_SHARD"):
        index, count = (int(n) for n in shard.split("/"))
        config.hook.pytest_deselected(items=[item for i, item in enumerate(items) if i % count != index - 1])
        items[:] = [item for i, item in enumerate(items) if i % count == index - 1]
    # the new ones first, as they may be long
    durations = getattr(config, "workerinput", {}).get("durations", {})
    items.sort(key=lambda item: durations.get(item.nodeid, math.inf), reverse=True)
    for item in items:
        if not ARCH:
            item.add_marker(pytest.mark.skip(reason=f"no platform of the tests for {os.uname().machine}"))
        if {"build_environment", "s3"} & set(getattr(item, "fixturenames", ())):
            item.add_marker(pytest.mark.podman)
        if item.get_closest_marker("podman") and not shutil.which("podman"):
            item.add_marker(pytest.mark.skip(reason="needs podman"))


@pytest.fixture(scope="session", autouse=True)
def shared_keys() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Signer, "gpg", shared.keys(KEPT / "keys"))
        yield


@pytest.fixture(autouse=True)
def first_keys(shared_keys: None) -> None:
    """Make the next keys the test generates the first ones, see shared.keys()."""
    shared.generated.clear()


@pytest.fixture(scope="session")
def build_environment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Build the image of the build environment of the test projects first, and resolve their lock, once for all the
    workers of pytest-xdist, rather than all of them at once, and return that prepared project: the tests in
    containers copy that template, the others do not need it.

    From then on, until the end of the session, the resolutions, and what the containers make, are shared by all the
    workers, see tests.shared, and each worker has its own dnf caches.
    """
    basetemp = tmp_path_factory.getbasetemp()
    xdist = "PYTEST_XDIST_WORKER" in os.environ
    directory = basetemp.parent if xdist else basetemp  # of all the workers of the session
    # Workers run real dnf transactions, with separate caches so their locks do not serialize the tests: in volumes,
    # with the others, rather than in the temporary files, often in memory, which the copies of all the workers fill
    cache_name = container._dnf_cache
    volumes: dict[str, str] = {}

    def worker_cache(project: Project) -> str:
        source = cache_name(project)
        if source not in volumes:
            volume = volumes[source] = f"{source}-test-{os.getpid()}"
            process.run(["podman", "volume", "create", volume], capture=True)
            process.run(
                ["podman", "run", "--rm", "--security-opt", "label=disable", "--volume", f"{source}:/from",
                 "--volume", f"{volume}:/to", container.base_image(project.on_host()), "flock", "--shared",
                 "/from/.xcraft.lock", "cp", "-a", "--reflink=auto", "/from/.", "/to"],
                capture=True,
            )  # fmt: skip
        return volumes[source]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(resolution, "_run", shared.resolutions(KEPT))
        patch.setattr(container, "_run_logged", shared.containers(KEPT / "containers"))
        patch.setenv("XCRAFT_TEST_SHARED", str(KEPT))  # for the builders, see UV
        with (directory / "build-environment.lock").open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            _build_toys(directory)
            root = directory / "template"
            if not (root / "xcraft.lock").exists():
                for path in KEPT.rglob("*"):  # unused for a week, like those of other versions of the tests
                    if path.is_file() and path.stat().st_mtime < time.time() - 7 * 86400:
                        path.unlink(missing_ok=True)
                shutil.rmtree(root, ignore_errors=True)
                shutil.copytree(PROJECT, root)
                (root / "xcraft.toml").write_text(TOML)
                native = Project(root, config()).on_host()
                resolution.prepare(native)
                built_image(native)
                cache_keys(native)
                pinned.repository(native)  # with the signatures of its packages checked
        try:
            if xdist:
                patch.setattr(container, "_dnf_cache", worker_cache)
                worker_cache(Project(root, config()).on_host())
            yield root
        finally:
            for volume in volumes.values():
                process.run(["podman", "volume", "rm", "-f", volume], check=False, capture=True)


@pytest.fixture
def real_containers(monkeypatch: pytest.MonkeyPatch, build_environment: Path) -> None:
    """Run the builds and the other containers for real, rather than sharing what they make, see tests.shared: for the
    tests of their duration, or of what differs each time.
    """
    monkeypatch.setattr(container, "_run_logged", getattr(container._run_logged, "__wrapped__", container._run_logged))


@pytest.fixture
def me(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make git give the changelog entries a user of its global configuration."""
    (gitconfig := tmp_path / "gitconfig").write_text("[user]\n\tname = Me\n\temail = me@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_environment: Path) -> Path:
    """Return a copy of the prepared test project, the project of xcraft: in the build environment, whose image is
    built the first time, which needs the network, see the podman marker.
    """
    root = tmp_path / "project"
    copy_project(root, build_environment)
    monkeypatch.setenv("XCRAFT_PROJECT", str(root))
    return root


@pytest.fixture(scope="session")
def s3(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    """Start a Garage server with a bucket, a key to write it, and public reads; return its settings."""
    garage_config = tmp_path_factory.mktemp("garage") / "garage.toml"
    garage_config.write_text(
        'metadata_dir = "/var/lib/garage/meta"\ndata_dir = "/var/lib/garage/data"\ndb_engine = "lmdb"\n'
        f'replication_factor = 1\nrpc_bind_addr = "[::]:3901"\nrpc_secret = "{secrets.token_hex(32)}"\n'
        '[s3_api]\ns3_region = "garage"\napi_bind_addr = "[::]:3900"\nroot_domain = ".s3.garage.localhost"\n'
        '[s3_web]\nbind_addr = "[::]:3902"\nroot_domain = ".web.garage.localhost"\nindex = "index.html"\n'
    )
    subprocess.run(["podman", "rm", "-f", "-t", "0", GARAGE], check=True, capture_output=True)
    subprocess.run(
        ["podman", "run", "-d", "--rm", "--name", GARAGE, "-p", f"127.0.0.1:{S3_PORT}:3900",
         "-p", f"127.0.0.1:{WEB_PORT}:3902", "-v", f"{garage_config}:/etc/garage.toml:ro,Z",
         "docker.io/dxflrs/garage:v2.1.0"],
        check=True, capture_output=True,
    )  # fmt: skip
    try:
        for _ in range(50):
            try:
                node = garage("node", "id", "-q").split("@")[0].strip()
                garage("layout", "assign", "-z", "dc1", "-c", "1G", node)  # once it listens, after it has an id
                break
            except subprocess.CalledProcessError:
                time.sleep(0.2)
        else:
            pytest.fail("the Garage server did not start")
        garage("layout", "apply", "--version", "1")
        garage("bucket", "create", "xcraft")
        key = garage("key", "create", "test")
        garage("bucket", "allow", "--read", "--write", "--owner", "xcraft", "--key", "test")
        garage("bucket", "website", "--allow", "xcraft")
        garage("bucket", "create", "xcraft-dev")
        garage("bucket", "allow", "--read", "--write", "xcraft-dev", "--key", "test")
        garage("bucket", "website", "--allow", "xcraft-dev")
        fields = dict(re.findall(r"^(Key ID|Secret key):\s+(\S+)$", key, re.MULTILINE))
        yield {"AWS_ACCESS_KEY_ID": fields["Key ID"], "AWS_SECRET_ACCESS_KEY": fields["Secret key"]}
    finally:
        subprocess.run(["podman", "rm", "-f", "-t", "0", GARAGE], check=True, capture_output=True)


@pytest.fixture(scope="session")
def build_signer(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, Path]:
    """Return the fingerprint of the key of the builds of the remote storage, like CI's, and its keyring."""
    if not shutil.which("gpg"):
        pytest.skip("needs gpg")  # for the manifests of all the trees
    home = tmp_path_factory.mktemp("build-key")
    home.chmod(0o700)
    signer = Signer("", home)
    signer.gpg("--passphrase", "", "--quick-generate-key", "CI test", "rsa2048", "sign", "never")
    fingerprint = next(
        line.split(":")[9]
        for line in signer.gpg("--with-colons", "--list-secret-keys").splitlines()
        if line.startswith("fpr:")
    )
    return fingerprint, home


@pytest.fixture
def storage_root(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_environment: Path,
    s3: dict[str, str],
    build_signer: tuple[str, Path],
) -> Path:
    """Return a copy of the test project, see root(), with the remote storage, its builds signed by build_signer:
    with builds and snapshots of its own, not to find those of the other tests in the storage, which they share, in a
    stage of its own, which the REMOTE and STAGE of the module of the test have.
    """
    root = tmp_path / "project"
    copy_project(root, build_environment)
    monkeypatch.setenv("XCRAFT_PROJECT", str(root))
    spec = root / "base/trivial/trivial.spec"
    # the same each time, for what is shared with the next sessions, see tests.shared
    spec.write_text(f"# {hashlib.sha256(request.node.nodeid.encode()).hexdigest()}\n{spec.read_text()}")
    monkeypatch.setattr(request.module, "STAGE", stage := f"test-{secrets.token_hex(4)}")
    remote = REMOTE.replace(
        "[remote.main]",
        f'[sign]\nkey = "{build_signer[0]}"\ngnupghome = "{build_signer[1]}"\n'
        f'[remote.main]\ntrusted_keys = ["{build_signer[0]}"]',
    ).replace("[publish]\n", f'[publish]\nstage = "{stage}"\n')
    monkeypatch.setattr(request.module, "REMOTE", remote)
    (root / "xcraft.toml").write_text(remote)
    monkeypatch.setenv("GNUPGHOME", str(tmp_path / "unused-keyring"))
    for name, value in s3.items():
        monkeypatch.setenv(name, value)
    return root


@pytest.fixture
def unprepared_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a copy of the test project, without its lock nor what xcraft resolved for it: for the tests failing or
    succeeding before any preparation, which need no build environment.
    """
    root = tmp_path / "project"
    copy_project(root)
    monkeypatch.setenv("XCRAFT_PROJECT", str(root))
    return root


# ssh, rsync and uv reaching the builder h, a directory of this machine standing for its home: no remote host in the
# tests
SSH = """#!/bin/sh
while [ $# -gt 0 ]; do case "$1" in -o|-p|-O) shift 2;; -*) shift;; *) break;; esac; done
shift
[ $# -eq 0 ] && exit 0
unset XCRAFT_DEV_COUNTER  # not forwarded
cd "$BUILDER_HOME" && PATH="${BUILDER_PATH:-$PATH}" exec /bin/sh -c "$*"
"""
RSYNC = """#!/bin/sh
for arg in "$@"; do
    shift
    case "$arg" in
        h:/*) set -- "$@" "${arg#h:}";;
        h:*) set -- "$@" "$BUILDER_HOME/${arg#h:}";;
        *) set -- "$@" "$arg";;
    esac
done
exec {rsync} "$@"
"""
# uv tool run --from <wheel> xcraft on the builder: the xcraft of this process, once the wheel there, without installing
# it, with what the tests share; uv otherwise
UV = """#!/bin/sh
[ "$1 $2 $3 $4" = "--quiet tool run --from" ] || exec {uv} "$@"
[ "$6" = xcraft ] && [ -f "$5" ] || { echo "unexpected: uv $*" >&2; exit 1; }
shift 6
PYTHONPATH={tests} exec {python} -m tests.shared "$@"
"""


@pytest.fixture
def builder(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return the home of h, the builder of the architecture of the tests, for the project `root`."""
    tools, home = tmp_path / "tools", tmp_path / "builder"
    tools.mkdir()
    home.mkdir()
    rsync, uv = shutil.which("rsync"), shutil.which("uv")
    assert rsync, "the builders need rsync"
    assert uv, "the development versions of xcraft need uv"
    for name, script in (
        ("ssh", SSH),
        ("rsync", RSYNC.replace("{rsync}", rsync)),
        (
            "uv",
            UV.replace("{uv}", uv).replace("{python}", sys.executable).replace("{tests}", str(PROJECT.parent.parent)),
        ),
    ):
        (tools / name).write_text(script)
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("BUILDER_HOME", str(home))
    # after those of the machine, of none, like xcraft clean, which cleans them all
    monkeypatch.setenv("XCRAFT_BUILDERS", f"{os.environ['XCRAFT_BUILDERS']},{ARCH}=h")
    monkeypatch.delenv("XCRAFT_BUILDER_XCRAFT", raising=False)
    return home
