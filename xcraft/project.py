"""The xcraft project: its configuration from ``xcraft.toml``, and where it keeps things."""

from __future__ import annotations

import fcntl
import getpass
import hashlib
import os
import re
import shutil
import sys
import threading
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, PositiveInt, field_validator, model_validator

from xcraft import branches, timings

if TYPE_CHECKING:
    from collections.abc import Generator

    from xcraft.packages import Package
    from xcraft.signing import Signer


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def own_id() -> str:
    """Return the id of this thread of this process, for what it makes at the same time as others: the threads of a
    command, like the builds running at once, make the same ones.
    """
    return f"{os.getpid()}-{threading.get_native_id()}"


def write_atomically(path: Path, text: str) -> None:
    """Write `text` to `path`, in full or not at all, even on a power loss, by several threads or commands at once."""
    tmp = path.with_name(f".{path.name}.{own_id()}")
    with tmp.open("w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    _sync(path.parent)


LAST_USE = "last-use"
"""The directory of the state recording when xcraft last used the caches without a date of their own, see
Project.used()."""


class ProjectLockedError(RuntimeError):
    """Raised when the lock of a project is held by another command."""


class ProjectNotFoundError(RuntimeError):
    """Raised when no project configuration can be found."""


class Repo(BaseModel):
    """A repository of the build environment."""

    model_config = ConfigDict(extra="forbid")

    baseurl: str
    """URL of the repository, where {arch} is the RPM architecture."""
    gpgkey: str | None = None
    """URL of the key signing its packages: several, separated by spaces."""
    gpgcheck: bool = True
    """Whether its packages are checked against the keys of `gpgkey`: not for a repository of unsigned packages, whose
    pins the lock lists in unsigned."""
    fingerprints: list[str] = []
    """The fingerprints of the keys the URLs of `gpgkey` must give, but those of the files of the image: a URL could
    give any other key otherwise."""
    includepkgs: list[str] = []
    """The only packages taken from the repository, when given."""
    source_baseurl: str = ""
    """URL of the source packages of the repository, with all their versions, for publishing them."""
    arches: list[str] = []
    """The RPM architectures it is for, all when not given."""

    @model_validator(mode="after")
    def _pinned_keys(self) -> Repo:
        self.fingerprints = [fingerprint(key) for key in self.fingerprints]
        if self.gpgcheck and not self.gpgkey:
            msg = f"{self.baseurl} needs a gpgkey, or gpgcheck = false, for packages not signed"
            raise ValueError(msg)
        if not self.fingerprints and any(not url.startswith("file://") for url in (self.gpgkey or "").split()):
            msg = f"gpgkey {self.gpgkey} needs the fingerprints of its keys, in fingerprints"
            raise ValueError(msg)
        return self


Platform = Literal["linux/amd64/v2", "linux/amd64", "linux/arm64"]


ARCHES: dict[Platform, str] = {"linux/amd64/v2": "x86_64_v2", "linux/amd64": "x86_64", "linux/arm64": "aarch64"}
"""The RPM architecture of each platform."""


_HOST: dict[str, Platform] = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}
"""The platform of each machine, for a host running none of the project's."""


StorageName = str
"""The name of a remote storage, [remote.<name>] of xcraft.toml: main, dev and private, which the builds are fetched
from, private on the embargo branches only, or any other, only written, see Config.remote."""


INTERNAL = ".xcraft"
"""The directory of the remote storage with what xcraft keeps for itself, apart from the published repositories and
ISOs."""


class Remote(BaseModel):
    """The shared storage of the source archives and the builds: public reads, authenticated S3 writes, with the
    credentials of AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or else of the keyring, see xcraft login.
    """

    model_config = ConfigDict(extra="forbid")

    url: str = ""
    """Base URL of the public reads, like the website endpoint of a Garage bucket: none for the private one."""
    s3_endpoint: str = ""
    """S3 API, for the writes."""
    credentials: str = ""
    """The name of its S3 credentials in the keyring, see xcraft login: the remotes with the same name share them. Its
    s3_endpoint, without one."""
    bucket: str = ""
    region: str = "garage"
    trusted_keys: list[str] = Field(default=[], validation_alias=AliasChoices("trusted_keys", "build_keys"))
    """Trusted fingerprints for verifying remote trees, including older release keys, in any order. Named build_keys
    before, which xcraft.toml may still have."""
    private: bool = Field(default=False, exclude=True)
    """Whether it is the private one, read through S3, with credentials: set by xcraft."""

    @property
    def credentials_name(self) -> str:
        """Return the name of its S3 credentials in the keyring: `credentials`, or else its endpoint."""
        return self.credentials or self.s3_endpoint

    @field_validator("trusted_keys")
    @classmethod
    def fingerprints(cls, keys: list[str]) -> list[str]:
        """Check they are fingerprints, and put them in uppercase, like gpg's status."""
        return [fingerprint(key) for key in keys]


def fingerprint(key: str) -> str:
    """Return the fingerprint `key`, of 40 hexadecimal digits, in uppercase, like the storage has the keys."""
    if not re.fullmatch(r"[0-9A-Fa-f]{40}", key):
        msg = f"not the fingerprint of a key, of 40 hexadecimal digits: {key}"
        raise ValueError(msg)
    return key.upper()


class Sign(BaseModel):
    """The key signing the published packages."""

    model_config = ConfigDict(extra="forbid")

    key: str
    """Fingerprint of the key, which gpg uses: it can be in an HSM, through gpg."""
    gnupghome: str = ""
    """The gpg keyring, gpg's default one when not given."""

    @field_validator("key")
    @classmethod
    def _fingerprint(cls, key: str) -> str:
        return fingerprint(key)


class Retention(BaseModel):
    """The older versions the latest snapshot of a cumulative stage keeps, for the hosts to go back."""

    model_config = ConfigDict(extra="forbid")

    days: PositiveInt | None = None
    """How long a version stays once out of the latest snapshot; for the life of the release without it."""
    keep: PositiveInt = 1
    """The versions always kept, the current one included, of the packages of the latest snapshot."""


class Stage(BaseModel):
    """What a stage keeps of its snapshots."""

    model_config = ConfigDict(extra="forbid")

    retention: Retention | None = None
    """The older versions its latest snapshot keeps, which makes it cumulative; exact without it."""
    mirrors: list[str] = []
    """The URLs of the mirrors of its latest snapshot, with the paths of the storage below them, which the metalinks
    list before our server."""
    snapshot_days: PositiveInt | None = None
    """How long its dated snapshots are kept, but the latest one; for the life of the release without it."""
    withdrawals: bool = True
    """Whether a publication may withdraw packages of its latest snapshot, by lower versions or other builds: refused
    otherwise, unless asked, for a stage the hosts must always upgrade in, like the release."""


class Stable(BaseModel):
    """The stable stage, whose latest snapshot is the release users have, see docs/build-numbering-design.md: the
    maintenance branches start from its commit, and the main branch adopts the builds of the release it merges.
    """

    model_config = ConfigDict(extra="forbid")

    stage: str
    """The name of the stage, which must not withdraw packages."""
    storage: StorageName = "main"
    """The remote storage of its snapshots, by name, whose trusted keys sign them."""


class Publish(BaseModel):
    """What xcraft publish makes."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="xcraft", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")
    """Name of the distribution, like xcp-ng, after which the .repo files and repositories of the snapshots are named:
    <name>-<stage>-<arch>.repo, with the repository <name>-<stage>-<snapshot> or -latest."""
    release: str = ""
    """Name of the release, in the paths of its repositories: needed to publish."""
    stage: str = Field(default_factory=getpass.getuser, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
    """Subdirectory of the release's repositories and ISOs; the current user by default."""
    extra: list[str] = []
    """Upstream packages to publish too, for convenience, like mc, with what they need."""
    build: bool = True
    """Whether to publish the build repository too: the upstream packages the builds need, not in the base one."""
    stages: dict[str, Stage] = {}
    """What the stages keep of their snapshots, by name: the others keep them all, and are exact."""
    stable: Stable | None = None
    """The stable stage, whose release the builds are numbered after, see Stable; none for a project without one."""

    @model_validator(mode="after")
    def _stable(self) -> Publish:
        if self.stable and self.stages.get(self.stable.stage, Stage()).withdrawals:
            msg = (
                f"publish.stable names the stage {self.stable.stage}, which may withdraw packages: set withdrawals = "
                f"false in [publish.stages.{self.stable.stage}]"
            )
            raise ValueError(msg)
        return self

    def is_stable(self, storage: StorageName) -> bool:
        """Return whether the stage published to is the stable one, in the remote storage `storage`."""
        return bool(self.stable and (self.stable.stage, self.stable.storage) == (self.stage, storage))

    def current(self) -> Stage:
        """Return what the stage published to keeps of its snapshots."""
        return self.stages.get(self.stage, Stage())


class Import(BaseModel):
    """What xcraft import makes of the packaging repositories and source RPMs."""

    model_config = ConfigDict(extra="forbid")

    branches: list[str] = ["master"]
    """Branches of the packaging repositories whose history is imported, when they have them."""
    srpm_branch: str = "srpm"
    """The branch of import/<pkg>/ getting the commits of the source RPMs without --branch, like XS-9.0."""
    removed: list[str] = []
    """Files removed from the source RPMs for legal reasons, each replaced by <file>.deleted-by-XCP-ng.txt."""


class Iso(BaseModel):
    """What xcraft iso makes, from the snapshot."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", pattern=r"^([A-Za-z0-9][A-Za-z0-9_.+-]*)?$")
    """Name of the distribution, which the ISOs are named after, like xcp-ng."""
    version: str = Field(default="", pattern=r"^([A-Za-z0-9][A-Za-z0-9_.+-]*)?$")
    """Version of the distribution the ISOs install, in their names."""
    volid: str | None = Field(default=None, pattern=r"^[A-Z0-9_.-]{1,32}$")
    """Volume id of the ISOs: the name and version, in capitals, with underscores, by default."""
    installer: list[str] = []
    """Packages of the installer's root filesystem, install.img, published too. The ISO needs the name and version, and
    the hook of the project, iso/hook."""
    packages: list[str] = []
    """Packages of the repository of the ISO, with what they need, unless --netinstall."""
    unattended: str = ""
    """Answer file of an unattended installation, relative to the project, which xcraft vm boot-iso --unattended serves
    to the installer, with the changes of --answer: it does not change the ISO."""
    fast: list[str] = []
    """Changes of the answer file of xcraft vm boot-iso --unattended --fast, like those of --answer, which make the
    installation faster, at the cost of what tests do not need."""

    @model_validator(mode="after")
    def _named(self) -> Iso:
        if self.installer and not (self.name and self.version):
            msg = "[iso] needs the name and version of the distribution with the installer's packages"
            raise ValueError(msg)
        return self

    @property
    def default_volid(self) -> str:
        """The volume id of the ISOs but the one of -V: the name and version, in capitals, with underscores."""
        return self.volid or re.sub(r"[^A-Z0-9]+", "_", f"{self.name}_{self.version}".upper())[:32]


class Extra(BaseModel):
    """An extra upstream RPM, not available from the repositories: ``{ url = "...", sha256 = "..." }``."""

    model_config = ConfigDict(extra="forbid")

    url: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    """Of the RPM the builds get: one of other contents at its URL fails them."""


class Config(BaseModel):
    """Settings of an xcraft project, from its ``xcraft.toml``."""

    model_config = ConfigDict(extra="forbid")

    base_image: str = Field(pattern=r"@sha256:[0-9a-f]{64}$")
    """Image the build environment is made from, pinned by its digest, which the build keys cover."""
    platforms: list[Platform] = Field(min_length=1)
    """Platforms of the builds: xcraft works on one at a time, see Project.find()."""
    repos: dict[str, Repo]
    """The only repositories of the build environment, with the local builds."""
    macro_files: list[str] = []
    """Files of RPM macros of the build environment, by path in the project, like those a package of the project
    installs: before `macros`, which override them."""
    macros: dict[str, str | Literal[False]] = {}
    """RPM macros of the build environment: false undefines one of rpm's configuration, which a macro file cannot."""
    packages: list[str] = []
    """Packages installed in the build environment, with those xcraft uses."""
    extra_upstream: dict[str, Extra] = {}
    """RPMs not available from the repositories, by name, pinned by their SHA-256."""
    release_suffixes: list[str] = []
    """Suffixes of the releases of the upstream packages rebuilt for an architecture, like AlmaLinux's .alma_altarch:
    the locks of the architectures have the same versions but for them."""
    repositories: list[str] = ["base"]
    """The repositories the packages are published in: directories of the project, with one subdirectory per package."""
    main_branch: str = "master"
    """The git branch CI makes the final builds of, which the build IDs of the packages are numbered against."""
    preview: str | None = None
    """The preview of the branch, like qcow2 for preview/qcow2: its builds are numbered +b<n>.0.<name>.<c>. Only the
    branch of the preview and its branches set it, from xcraft branch preview: its changes land on the main branch
    without it, see docs/build-numbering-design.md."""
    maintenance: str | None = None
    """The maintenance branch, like 9.0 for maint/9.0 or xsa-123 for maint/xsa-123: its builds are numbered +b<n>.<m>
    after the release's. Only the branch and its branches set it, from xcraft branch maint."""
    embargo: str | None = None
    """The embargo branch, like xsa-123 for embargo/xsa-123: its builds are numbered as a maintenance branch's, and go
    to the private remote storage only. Only the branch and its branches set it, from xcraft branch embargo."""

    @model_validator(mode="before")
    @classmethod
    def _no_branch_patterns(cls, data: object) -> object:
        if isinstance(data, dict) and (old := [k for k in branches.OLD_SETTINGS if k in data]):
            msg = (
                f"{', '.join(old)} no longer exist: the official branches are master, maint/<name>, embargo/<name> "
                "and preview/<name>, and the xcraft.toml of a branch declares its line, with maintenance, embargo or "
                "preview, see xcraft branch"
            )
            raise ValueError(msg)
        return data

    import_: Import = Field(default=Import(), alias="import")
    remote: dict[StorageName, Remote] = {}
    """The remote storages, by name: the main and developer buckets, each with its public URL and S3 settings, and the
    private one of the embargo branches, without url, used on them only. Any other, like release, is only written, by
    publish and push isos with --to, never read for the builds."""

    @field_validator("remote")
    @classmethod
    def _remote_names(cls, remotes: dict[str, Remote]) -> dict[str, Remote]:
        if bad := [name for name in remotes if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name)]:
            msg = f"remote names are lowercase letters, digits, _ and -: {', '.join(bad)}"
            raise ValueError(msg)
        return remotes

    logo: str | None = None
    """Link to the logo image of the project, shown at the top of the pages of the remote storage."""
    publish: Publish = Field(default_factory=Publish)
    ccache_size: dict[str, str] = {}
    """The maximum size of the compiler cache of packages, by name, like 20G: 5G for the others."""
    release_in_files: list[str] = []
    """The packages with their release in their files, like a kernel in its uname. Their rebuilds are only the same as
    the build of the main branch with its build number: they are made with it first, to be compared."""
    same_version: list[list[str]] = []
    """Groups of packages with the same version, like kernel and kernel-headers: bump --version updates them all."""
    iso: Iso = Iso()
    sign: Sign | None = None
    """The key signing the published packages: they are not signed without one."""

    @model_validator(mode="after")
    def _remotes(self) -> Config:
        if missing := [name for name, storage in self.remote.items() if not storage.url and name != "private"]:
            msg = f"the url of the public reads of remote.{missing[0]} is missing"
            raise ValueError(msg)
        if (dev := self.remote.get("dev")) and dev.trusted_keys:
            msg = (
                "remote.dev cannot have trusted_keys: the keys of all the buckets are trusted, see docs/pr-ci-design.md"
            )
            raise ValueError(msg)
        if self.preview is not None and not re.fullmatch(branches.PREVIEW_NAME, self.preview):
            msg = (
                f"the preview {self.preview} isn't lowercase letters and numbers without leading zeros, "
                "from a letter, so rpm can't order its builds by it"
            )
            raise ValueError(msg)
        for kind in ("maintenance", "embargo"):
            if (name := getattr(self, kind)) is not None and not re.fullmatch(branches.LINE_NAME, name):
                msg = f"the {kind} {name} isn't letters, digits, ., _ and -, from a letter or a digit"
                raise ValueError(msg)
        if len(declared := [k for k in branches.DECLARATIONS if getattr(self, k) is not None]) > 1:
            msg = f"xcraft.toml declares several lines, {' and '.join(declared)}: a branch is of one line only"
            raise ValueError(msg)
        if storage := self.remote.get("private"):
            url = storage.url or f"{storage.s3_endpoint.rstrip('/')}/{storage.bucket}"  # for the messages
            self.remote["private"] = storage.model_copy(update={"private": True, "url": url})
        return self


_held: set[Path] = set()
"""The roots of the projects whose lock this process holds."""
_users: dict[Path, int] = {}
"""The descriptors of the roots of the projects this process uses, with their shared lock, see Project.use()."""


@dataclass
class Project:
    """An xcraft project rooted at the directory containing ``xcraft.toml``."""

    root: Path
    config: Config
    platform: Platform = "linux/amd64/v2"
    """The platform xcraft works on, one of the configuration's: see find()."""
    frozen: bool = False
    """Whether the lock cannot change, with --locked."""
    promoted: bool = False
    """Whether the build IDs are those recorded, which a promotion checks, see buildid.check_recorded(), rather than
    numbered against the branches, like those of a maintenance branch deleted since."""
    readonly: bool = False
    """Whether the command only reads the project, like xcraft status: the locks it updates change in memory only, and
    it never holds the project exclusively."""
    written: dict[Path, str] = field(default_factory=dict, repr=False, compare=False)
    """The files changed in memory when `readonly`, by path, shared by the project on all its platforms."""
    conflicted: set[str] = field(default_factory=set, repr=False, compare=False)
    """The packages of the merge conflicts of xcraft.builds, which drop_gone() dropped, for the next update of the build
    IDs to number them again."""
    signer: Signer | None = None
    """The key signing the builds of the command, see xcraft.signing.build_signer()."""
    waits: dict[str, list[str]] = field(default_factory=dict, repr=False, compare=False)
    """The capabilities each binary package misses that only packages of ours without builds provide: dependencies for
    the plan only, see planned_deps."""
    specs: dict[str, dict[str, Package]] = field(default_factory=dict, repr=False, compare=False)
    """The packages parsed for each platform, shared by the project on all its platforms, so that a command parses them
    once by platform."""

    @classmethod
    def find(cls, arch: str | None = None, *, use: bool = True) -> Project:
        """Find $XCRAFT_PROJECT, or search upward from the current directory, then the xcraft executable.

        It works on the platform of `arch`, $XCRAFT_ARCH, or the host's, or else the first one of the configuration.
        This process uses it unless not `use`, for the commands only reading the logs, like xcraft log -f during xcraft
        clean.
        """
        # resolved: the containers mount it, and links are resolved against it
        candidates = (
            [Path(os.environ["XCRAFT_PROJECT"]).resolve()]
            if "XCRAFT_PROJECT" in os.environ
            else [Path.cwd(), *Path.cwd().parents, *Path(sys.argv[0]).resolve().parents]
        )
        if not (root := next((d for d in candidates if (d / "xcraft.toml").exists()), None)):
            msg = f"no xcraft.toml in {candidates[0]}" + ("" if "XCRAFT_PROJECT" in os.environ else " or its parents")
            if "XCRAFT_PROJECT" not in os.environ:
                msg += f", or the parents of {Path(sys.argv[0]).resolve()}"
            raise ProjectNotFoundError(msg)
        project = cls.at(root, arch)
        if use:
            project.use()
        return project

    @classmethod
    def at(cls, root: Path, arch: str | None = None) -> Project:
        """Return the project of `root`, on the platform of `arch`, see find()."""
        with (root / "xcraft.toml").open("rb") as f:
            config = Config.model_validate(tomllib.load(f))
        platforms: dict[str, Platform] = {ARCHES[p]: p for p in config.platforms}
        if arch := arch or os.environ.get("XCRAFT_ARCH"):
            if arch not in platforms:
                msg = f"{arch} is not an architecture of the project: {', '.join(platforms)}"
                raise RuntimeError(msg)
            return cls(root, config, platforms[arch])
        return next((p for p in cls(root, config).all_platforms() if p.native), cls(root, config, config.platforms[0]))

    @property
    def arch(self) -> str:
        """The RPM architecture of the platform."""
        return ARCHES[self.platform]

    @property
    def native(self) -> bool:
        """Whether the host runs the platform, like x86_64_v2 on x86_64, rather than emulating it."""
        return self.arch.startswith(os.uname().machine)

    @property
    def first(self) -> str:
        """The RPM architecture of the first platform of the configuration, whose findings the lock shares."""
        return ARCHES[self.config.platforms[0]]

    def all_platforms(self) -> list[Project]:
        """Return the project on each platform of the configuration."""
        return [replace(self, platform=platform) for platform in self.config.platforms]

    def on_host(self) -> Project:
        """Return the project on a platform the host runs natively: one of the configuration's, or else the host's."""
        if native := next((p for p in self.all_platforms() if p.native), None):
            return native
        if (machine := os.uname().machine) not in _HOST:
            msg = f"the host runs none of the platforms of the project, nor a supported one: {machine}"
            raise RuntimeError(msg)
        return replace(self, platform=_HOST[machine])

    @property
    def repos(self) -> dict[str, Repo]:
        """The repositories of the build environment for the platform."""
        return {name: repo for name, repo in self.config.repos.items() if not repo.arches or self.arch in repo.arches}

    @cached_property
    def package_dirs(self) -> dict[str, Path]:
        """The directory of each package, by name, but the hidden ones, like those of imports in progress."""
        dirs: dict[str, Path] = {}
        for path in sorted(p for repo in self.config.repositories for p in (self.root / repo).glob("[!.]*/")):
            if path.name in dirs:
                msg = f"{path.name} is in two repositories: {dirs[path.name].parent.name} and {path.parent.name}"
                raise RuntimeError(msg)
            dirs[path.name] = path
        return dirs

    @property
    def id(self) -> str:
        """Short id of the project, from its path, in the names it shares with other projects, like containers'."""
        return hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:8]

    @property
    def state(self) -> Path:
        """Directory of everything xcraft generates: caches, logs, build trees."""
        return self.root / ".xcraft"

    @property
    def source_cache(self) -> Path:
        """Source archives, as ``<sha256>/<filename>``."""
        return self.state / "cache/sources"

    @property
    def parsed(self) -> dict[str, Package]:
        """The packages, by name, from their specs, as parsed for the platform, once."""
        from xcraft.packaging.specs import load_packages  # noqa: PLC0415, which needs the project

        if self.platform not in self.specs:
            self.specs[self.platform] = load_packages(self)
        return self.specs[self.platform]

    @parsed.setter
    def parsed(self, packages: dict[str, Package]) -> None:
        self.specs[self.platform] = packages

    @cached_property
    def packages(self) -> dict[str, Package]:
        """The packages, by name, with what their builds found in the lock of the builds."""
        from xcraft.buildenv.buildlock import load_builds, locked_packages  # noqa: PLC0415

        return locked_packages(self.parsed, load_builds(self), self.arch)

    @cached_property
    def spec_deps(self) -> dict[str, set[str]]:
        """The build dependencies of each package from the specs and the root of the image, which the build roots are
        resolved with: not the packages of ours replacing upstream ones of the build roots.
        """
        from xcraft.buildenv.graph import build_deps  # noqa: PLC0415, which needs the project
        from xcraft.buildenv.resolution import resolve_image  # noqa: PLC0415

        return build_deps(self.packages, resolve_image(self).root)

    @cached_property
    def deps(self) -> dict[str, set[str]]:
        """The build dependencies of each package: those of spec_deps and the packages of ours its build root gets
        rather than the upstream ones, like kernel-headers with gcc.
        """
        from xcraft.buildenv.graph import build_deps  # noqa: PLC0415, which needs the project
        from xcraft.buildenv.lock import cached_lock  # noqa: PLC0415
        from xcraft.buildenv.resolution import resolve_image  # noqa: PLC0415

        return build_deps(self.packages, resolve_image(self).root, cached_lock(self).roots.of(self.arch))

    @cached_property
    def planned_deps(self) -> dict[str, set[str]]:
        """The build dependencies of each package, with the packages of ours their builds wait for: to build first,
        though the keys do not depend on them.
        """
        from xcraft.buildenv.graph import waited_deps  # noqa: PLC0415, which needs the project

        return waited_deps(self.deps, self.packages, self.waits)

    def refresh(self) -> None:
        """Forget the packages and their dependencies, after a change of the locks or of the waits."""
        for name in ("packages", "spec_deps", "deps", "planned_deps"):
            self.__dict__.pop(name, None)

    def used(self, path: str) -> Path:
        """Return `path` of the state, like cache/checks, recording its use in last-use/<path>, which xcraft clean
        keeps it for: the mtime of a directory does not change when its files are read.
        """
        marker = self.state / LAST_USE / path
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        return self.state / path

    def log(self, package: str) -> Path:
        """Return the log of the last build of `package`."""
        return self.state / "logs" / f"{package}.log"

    @contextmanager
    def tmp_dir(self, name: str) -> Generator[Path]:
        """Return a new temporary directory in .xcraft/tmp/ for `name` in this thread, removed on success, but kept on
        errors, to debug them.
        """
        tmp = self.state / "tmp" / f"{name}-{own_id()}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        yield tmp
        shutil.rmtree(tmp)

    def use(self) -> None:
        """Use the project along with the other commands until this process exits: xcraft clean, which removes what they
        may read, runs without another command, see sole_use().
        """
        if self.root in _users:
            return
        timings.use(self.state / "logs")
        # of the root, which a command failing early, before making .xcraft/, has
        f = _users[self.root] = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            from xcraft.display import activity  # noqa: PLC0415

            with activity("waiting for xcraft clean"):
                fcntl.flock(f, fcntl.LOCK_SH)

    @contextmanager
    def sole_use(self) -> Generator[None]:
        """Hold the project exclusively, while no other xcraft command uses it, see use()."""
        self.use()
        with self.exclusive():
            try:
                fcntl.flock(_users[self.root], fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                msg = "other xcraft commands use this project, so it can't be held alone: run again once they are done"
                raise ProjectLockedError(msg) from None
            try:
                yield
            finally:
                fcntl.flock(_users[self.root], fcntl.LOCK_SH)

    def read(self, path: Path) -> str | None:
        """Return the text of the file `path` of the project, as changed in memory, if it was, or None without it."""
        if (text := self.written.get(path)) is not None:
            return text
        return path.read_text() if path.exists() else None

    def write(self, path: Path, text: str) -> None:
        """Write the file `path` of the project, or change it in memory only when `readonly`."""
        if self.readonly:
            self.written[path] = text
        else:
            write_atomically(path, text)

    @contextmanager
    def exclusive(self) -> Generator[None]:
        """Hold the project exclusively, for the commands changing its packages or what xcraft generates, again while
        held, also through the project on another platform. Not when `readonly`.
        """
        if self.root in _held or self.readonly:
            yield
            return
        self.state.mkdir(exist_ok=True)
        with (self.state / "lock").open("w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                msg = (
                    "another xcraft command is building or changing this project, so this command can't change it: run "
                    "again once the other is done"
                )
                raise ProjectLockedError(msg) from None
            _held.add(self.root)
            try:
                yield
            finally:
                _held.remove(self.root)
