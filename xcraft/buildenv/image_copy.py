"""Our copy of the base image, in the remote storage, for when its registry drops it, like the copy of the pinned
upstream packages, see xcraft.buildenv.upstream_copy and docs/upstream-mirror-design.md.

The blobs of the image as its registry serves them, by SHA-256, in ``.xcraft/upstream-images/blobs/sha256/``, like
an OCI layout: its index, the manifest of each platform copied, their configurations and their layers, append-only, the
layers shared by the images being stored once. As they are, each is checked against its digest, from the one
`base_image` pins in xcraft.toml: a copy of other contents is refused. xcraft push image copies them from the
registry; container.base_image() pulls the image from the copy when the registry cannot give it.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from xcraft import process
from xcraft.display import activity
from xcraft.process import sha256_of, thread_pool
from xcraft.project import INTERNAL
from xcraft.storage import remote

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from xcraft.project import Project, Remote

PREFIX = f"{INTERNAL}/upstream-images/blobs/sha256"

_ACCEPT = ", ".join(
    f"application/vnd.{kind}"
    for kind in (
        "oci.image.index.v1+json",
        "oci.image.manifest.v1+json",
        "docker.distribution.manifest.list.v2+json",
        "docker.distribution.manifest.v2+json",
    )
)
"""The documents an image can be pinned by, an index of the manifests of its platforms, or the manifest of one."""

type Get = Callable[[str, Path], bool]
"""Download the blob of a digest, like ``sha256:<hex>``, to a path, and return whether its source has it."""


class ImageError(RuntimeError):
    """Raised when the base image cannot be copied, or its copy is not the pinned image."""


class _Platform(BaseModel):
    os: str = ""
    architecture: str = ""
    variant: str | None = None


class _Descriptor(BaseModel):
    """A blob of an image, as its index or its manifest describes it: with the fields xcraft does not read, as the
    OCI layout of the copy gives the descriptor of its manifest to podman.
    """

    model_config = ConfigDict(extra="allow")
    media_type: str = Field("", alias="mediaType")
    digest: str
    size: int
    platform: _Platform = _Platform()


class _Document(BaseModel):
    """An index of the manifests of the platforms of an image, or the manifest of one, which has layers."""

    media_type: str = Field("", alias="mediaType")
    manifests: list[_Descriptor] = []
    layers: list[_Descriptor] | None = None


class _Manifest(BaseModel):
    config: _Descriptor
    layers: list[_Descriptor]


class _Token(BaseModel):
    token: str = ""
    access_token: str = ""


def _registry(ref: str) -> tuple[str, str, str]:
    """Return the URL of the registry of the image reference `ref`, its repository and its digest: of Docker Hub
    without a registry, and over http for one of this machine, like Docker.
    """
    name, digest = ref.split("@", 1)
    host, _, path = name.partition("/")
    if not path or ("." not in host and ":" not in host and host != "localhost"):
        host, path = "docker.io", name
    if host == "docker.io":
        host, path = "registry-1.docker.io", path if "/" in path else f"library/{path}"
    if ":" in path.rsplit("/", 1)[-1]:  # its tag, which the digest overrides
        path = path.rsplit(":", 1)[0]
    scheme = "http" if host.split(":")[0] in ("localhost", "127.0.0.1") else "https"
    return f"{scheme}://{host}", path, digest


def _token(challenge: str) -> str:
    """Return an anonymous token of the registry for the Bearer `challenge` of its answer to a request without one."""
    fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    if not challenge.startswith("Bearer ") or "realm" not in fields:
        msg = (
            "the registry asks for an authentication that isn't supported, so the base image can't be downloaded "
            f"from it: {challenge}"
        )
        raise ImageError(msg)
    query = urllib.parse.urlencode({k: v for k, v in fields.items() if k in ("service", "scope")})
    with urllib.request.urlopen(f"{fields['realm']}?{query}", timeout=process.TIMEOUT) as response:  # noqa: S310, of the registry
        answer = _Token.model_validate_json(response.read())
    return answer.token or answer.access_token


def _from_registry(ref: str) -> Get:
    """Return the downloads of the blobs of the image `ref` from its registry, with its anonymous token once asked."""
    url, repository, pinned = _registry(ref)
    token: list[str] = []

    def get(digest: str, dest: Path) -> bool:
        # the index and the manifests, named so by _manifests(), by the API of the manifests, as the registry wants
        kind = "manifests" if digest == pinned or dest.name.endswith(".manifest") else "blobs"
        headers = {"Accept": _ACCEPT} | ({"Authorization": f"Bearer {token[0]}"} if token else {})
        try:
            process.download(f"{url}/v2/{repository}/{kind}/{digest}", dest, headers=headers)
        except urllib.error.HTTPError as e:
            if e.code != HTTPStatus.UNAUTHORIZED or token:
                raise
            token.append(_token(e.headers.get("WWW-Authenticate", "")))
            return get(digest, dest)
        return True

    return get


def _checked(get: Get, digest: str, dest: Path) -> bool:
    """Download the blob `digest` with `get` to `dest`, and return whether its source has it: an ImageError raised
    when it has other contents.
    """
    if not get(digest, dest):
        return False
    if f"sha256:{sha256_of(dest)}" != digest:
        msg = f"the blob {digest} of the base image has contents of another digest, so it can't be used"
        raise ImageError(msg)
    return True


def _platform_manifest(document: _Document, platform: str) -> _Descriptor:
    """Return the descriptor of the manifest of `platform`, like ``linux/amd64/v2``, in the index `document`."""
    os, architecture, *variant = platform.split("/")
    for descriptor in document.manifests:
        found = descriptor.platform
        if (found.os, found.architecture) == (os, architecture) and found.variant in (
            variant or [None, "v8"]  # arm64's only variant, which an image may not tell
        ):
            return descriptor
    msg = f"the base image has no manifest for {platform}"
    raise ImageError(msg)


def _manifests(ref: str, platform: str, get: Get, blobs: Path) -> tuple[list[str], _Descriptor] | None:
    """Return the digests of the index of the image `ref` and of the manifest of `platform`, downloaded with `get` into
    `blobs`, named after their digests, and the descriptor of that manifest, or None when the source of `get` misses
    them. An image pinned by its manifest, of one platform, has no index.
    """
    pinned = ref.split("@", 1)[1]
    if not _checked(get, pinned, blobs / f"{pinned[7:]}.manifest"):
        return None
    document = _Document.model_validate_json((blobs / f"{pinned[7:]}.manifest").read_bytes())
    if document.layers is not None:
        size = (blobs / f"{pinned[7:]}.manifest").stat().st_size
        return [pinned], _Descriptor(mediaType=document.media_type, digest=pinned, size=size)
    descriptor = _platform_manifest(document, platform)
    if not _checked(get, descriptor.digest, blobs / f"{descriptor.digest[7:]}.manifest"):
        return None
    return [pinned, descriptor.digest], descriptor


def _layers(manifest: Path) -> list[str]:
    """Return the digests of the configuration and the layers of the manifest `manifest`."""
    document = _Manifest.model_validate_json(manifest.read_bytes())
    return [document.config.digest, *(layer.digest for layer in document.layers)]


def _from_storage(storage: Remote) -> Get:
    """Return the downloads of the blobs of the copy of `storage`."""
    return lambda digest, dest: remote.download(storage, f"{PREFIX}/{digest[7:]}", dest)


def push_image(project: Project, storage: Remote) -> bool:
    """Copy to `storage` the blobs of the base image of the platform of `project` it misses, from its registry, the
    manifests last, as they tell the copy is complete, and return whether it missed any. Raise an ImageError, or an
    OSError, when the registry cannot give them.
    """
    ref = project.config.base_image
    with project.tmp_dir("image-copy") as blobs:
        if found := _manifests(ref, project.platform, _from_storage(storage), blobs):
            paths = [f"{PREFIX}/{d[7:]}" for d in _layers(blobs / f"{found[1].digest[7:]}.manifest")]
            if len(remote.existing(storage, paths)) == len(paths):
                return False
        registry = _from_registry(ref)
        with activity(f"getting the base image of {project.arch} from its registry"):
            if not (found := _manifests(ref, project.platform, registry, blobs)):
                msg = f"the registry of {ref} doesn't have this image for {project.platform}"
                raise ImageError(msg)
            layers = _layers(blobs / f"{found[1].digest[7:]}.manifest")
            have = remote.existing(storage, [f"{PREFIX}/{d[7:]}" for d in layers])
            missing = [d for d in layers if f"{PREFIX}/{d[7:]}" not in have]
            with thread_pool(remote.REQUESTS) as pool:
                list(pool.map(lambda d: _checked(registry, d, blobs / d[7:]), missing))
        with activity(f"copying the base image of {project.arch} to the storage"):
            remote.transfer(storage, {f"{PREFIX}/{d[7:]}": blobs / d[7:] for d in missing})
            for digest in reversed(found[0]):  # the index last
                remote.upload(storage, f"{PREFIX}/{digest[7:]}", blobs / f"{digest[7:]}.manifest")
    return True


def _pulled(project: Project, storage: Remote, layout: Path) -> str | None:
    """Return the id of the base image of the platform of `project`, pulled from the copy of `storage`, through the
    OCI layout `layout`, or None when the copy misses it, or the storage cannot be reached.
    """
    ref, stored = project.config.base_image, _from_storage(storage)
    (blobs := layout / "blobs/sha256").mkdir(parents=True)
    try:
        if not (found := _manifests(ref, project.platform, stored, blobs)):
            return None
        manifest = blobs / f"{found[1].digest[7:]}.manifest"
        layers = _layers(manifest)
        with thread_pool(remote.REQUESTS) as pool:
            if not all(pool.map(lambda d: _checked(stored, d, blobs / d[7:]), layers)):
                return None
    except remote.RemoteError:
        return None
    manifest.rename(blobs / found[1].digest[7:])
    (layout / "oci-layout").write_text('{"imageLayoutVersion": "1.0.0"}\n')
    (layout / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [found[1].model_dump(by_alias=True, exclude_unset=True)]})
    )
    pulled = process.run(["podman", "pull", "-q", "--platform", project.platform, f"oci:{layout}"], capture=True)
    if (image := pulled.stdout.split()[-1]) != layers[0][7:]:
        msg = f"the copy of the base image is not {ref}"
        raise ImageError(msg)
    return image


def restored_image(project: Project) -> str | None:
    """Return the id of the base image of the platform of `project`, pulled from the copy of the first storage of
    main and dev having it, or None when none has it. Each blob is checked against its digest, from the pinned one:
    a copy of other contents raises an ImageError.
    """
    for name in ("main", "dev"):
        if storage := project.config.remote.get(name):
            with (
                activity(f"pulling the base image of {project.arch} from the copy of the {name} storage"),
                project.tmp_dir("image-layout") as layout,
            ):
                if image := _pulled(project, storage, layout):
                    return image
    return None
