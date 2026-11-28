"""The shared storage: public reads over http(s), authenticated writes with S3.

It has the published repositories and ISOs, in ``repos/`` and ``isos/``, and,
in ``.xcraft/``, what xcraft keeps for itself: the source archives, as
``.xcraft/sources/<sha256>/<filename>`` like the local source cache, and the
builds, as ``.xcraft/builds/<arch>/<package>/<key>/`` trees, with the signed
builds, the compiler caches, the resolutions, the public keys, the ISOs of the checkouts, and the
copy of the pinned upstream packages, see xcraft.upstream_copy.
Garage, like other S3 storages, stores identical files once: copies cost
nothing, so builds are stored as their files, for the published repositories
to be copies of them.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import functools
import hashlib
import itertools
import os
import re
import tempfile
import urllib.error
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlparse

from pydantic import BaseModel, field_validator

from xcraft import process
from xcraft.display import TreeProgress, download_progress
from xcraft.process import log, thread_pool
from xcraft.project import INTERNAL
from xcraft.signing import Signer, SigningError, dev_signer
from xcraft.sources import sha256_of

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    import urllib3
    from mypy_boto3_s3 import S3Client

    from xcraft.project import Project, Remote


class Located(NamedTuple):
    """A file of another storage, which the copies to a storage read server-side: on the same S3 service."""

    storage: Remote
    path: str


class RemoteError(RuntimeError):
    """Raised when the shared storage cannot be used."""


def _url(storage: Remote, path: str) -> str:
    return f"{storage.url.rstrip('/')}/{path}"


def _s3_url(storage: Remote, path: str) -> str:
    return f"s3://{storage.bucket}/{path}"


MANY = 64
"""The requests at the same time for the trees of many small files, like the compiler caches: the storage takes ~70ms
to write each, which more requests at once hide."""


@functools.cache
def _pool() -> urllib3.PoolManager:
    """Return the connections to the storages, reused: a new one takes several round trips, with TLS."""
    import urllib3  # noqa: PLC0415, imported once needed, like urllib.request: not at each start, like the completions'

    return urllib3.PoolManager(maxsize=MANY)


def _pooled(url: str) -> bool:
    """Return whether `url` is requested through _pool(): not through a proxy, which only urllib knows."""
    import urllib.request  # noqa: PLC0415

    parsed = urlparse(url)
    return parsed.scheme not in urllib.request.getproxies() or bool(urllib.request.proxy_bypass(parsed.hostname or ""))


def _request(method: str, url: str) -> urllib3.BaseHTTPResponse:
    """Request `url`, failing like urllib, with an OSError, an HTTPError for an HTTP error."""
    import urllib3  # noqa: PLC0415

    try:
        response = _pool().request(method, url, preload_content=False)
    except urllib3.exceptions.HTTPError as e:
        raise urllib.error.URLError(e) from e
    if response.status >= 400:  # noqa: PLR2004
        response.drain_conn()
        response.release_conn()
        import email.message  # noqa: PLC0415

        raise urllib.error.HTTPError(url, response.status, response.reason or "", email.message.Message(), None)
    return response


def _absent_or_raise(storage: Remote, path: str, error: OSError) -> bool:
    """Return False when `error` is that the storage does not have `path`, or raise it as a RemoteError."""
    if isinstance(error, urllib.error.HTTPError) and error.code == 404:  # noqa: PLR2004
        return False
    msg = f"{_url(storage, path)}: {error}"
    raise RemoteError(msg) from error


def _read_privately(storage: Remote, path: str, dest: Path | None) -> bool:
    """Return whether the private storage has `path`, downloaded to `dest`, if given, through S3."""
    from botocore.exceptions import ClientError  # noqa: PLC0415

    log.debug("%s %s", "downloading" if dest else "checking", _s3_url(storage, path))
    with writing(storage, f"read {path}") as s3:
        try:
            if dest:
                s3.download_file(storage.bucket, path, str(dest))
            else:
                s3.head_object(Bucket=storage.bucket, Key=path)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return False
            raise
    return True


def exists(storage: Remote, path: str) -> bool:
    """Return whether the shared storage has `path`."""
    import urllib.request  # noqa: PLC0415

    if storage.private:
        return _read_privately(storage, path, None)
    url = _url(storage, path)
    log.debug("checking %s", url)
    try:
        if _pooled(url):
            _request("HEAD", url).release_conn()
        else:
            urllib.request.urlopen(urllib.request.Request(url, method="HEAD")).close()  # noqa: S310
    except OSError as e:
        return _absent_or_raise(storage, path, e)
    return True


REQUESTS = 16
"""The requests at the same time to the storage, many of which are only small: the time is in their round trips."""


SINGLE = 8 * 2**20
"""The size of the files uploaded in one request, rather than in parts: those smaller than the parts of boto3."""


def existing(storage: Remote, paths: list[str]) -> set[str]:
    """Return those of `paths` the shared storage has, asking for them concurrently."""
    with thread_pool(REQUESTS) as pool:
        return {path for path, found in zip(paths, pool.map(lambda p: exists(storage, p), paths), strict=True) if found}


_BLOCK = 1 << 16


def _get(url: str, dest: Path, report: Callable[[int, int, int], None]) -> None:
    """Download `url` to `dest` like process.download(), over the connections of _pool()."""
    import urllib3  # noqa: PLC0415

    log.debug("downloading %s to %s", url, dest)
    response = _request("GET", url)
    try:
        total = int(response.headers.get("Content-Length", -1))
        with dest.open("wb") as file:
            for blocks, chunk in enumerate(response.stream(_BLOCK, decode_content=False), 1):
                file.write(chunk)
                report(blocks, _BLOCK, total)
    except urllib3.exceptions.HTTPError as e:
        raise urllib.error.URLError(e) from e
    finally:
        response.release_conn()


def download(
    storage: Remote,
    path: str,
    dest: Path,
    on_line: Callable[[str], None] = lambda _: None,
    report: Callable[[int, int, int], None] | None = None,
) -> bool:
    """Download `path` to `dest`, its progress given to `on_line`, or to the ``urlretrieve`` hook `report`, and return
    whether the shared storage has it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(f"{dest.name}.part")
    if storage.private:
        if not _read_privately(storage, path, part):
            part.unlink(missing_ok=True)
            return False
        part.rename(dest)
        return True
    try:
        report = report or download_progress(on_line)
        if _pooled(url := _url(storage, path)):
            _get(url, part, report)
        else:
            process.download(url, part, report)
    except OSError as e:
        part.unlink(missing_ok=True)
        return _absent_or_raise(storage, path, e)
    part.rename(dest)
    return True


@functools.cache
def _s3(endpoint: str, region: str, access_key: str, secret_key: str, session_token: str) -> S3Client:
    """Return the client of the storage, made once: a new one opens new connections, for each request."""
    import boto3  # noqa: PLC0415, only for the writes, and slow to import
    from botocore.config import Config  # noqa: PLC0415

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        aws_session_token=session_token or None,
        # the concurrent requests, and the parts of the uploads of large files
        config=Config(max_pool_connections=MANY),
    )


KEYRING = "xcraft"
"""The service of the S3 credentials in the keyring, by S3 endpoint: a key has its rights on the buckets of its server,
like writing the dev bucket and reading the main one, for the server-side copies from one to the other."""


class Credentials(NamedTuple):
    """S3 credentials, and where they come from: the environment or the keyring."""

    key: str
    secret: str
    token: str = ""
    source: str = "keyring"


def credentials(endpoint: str) -> Credentials | None:
    """Return the S3 credentials of the server of `endpoint`: those of the environment, else those of the keyring, if
    any.
    """
    if (key := os.environ.get("AWS_ACCESS_KEY_ID")) and (secret := os.environ.get("AWS_SECRET_ACCESS_KEY")):
        return Credentials(key, secret, os.environ.get("AWS_SESSION_TOKEN", ""), "environment")
    import keyring  # noqa: PLC0415, slow to import
    from keyring.errors import KeyringError  # noqa: PLC0415

    try:
        stored = keyring.get_password(KEYRING, endpoint)
    except KeyringError as e:  # like without a Secret Service, over SSH
        log.debug("no keyring: %s", e)
        return None
    return Credentials(*stored.split(":", 1)) if stored and ":" in stored else None


def _client(storage: Remote, given: Credentials | None = None) -> S3Client:
    """Return the S3 client of `storage`, with the `given` credentials, or else those of its server."""
    if not (storage.s3_endpoint and storage.bucket):
        msg = "pushing needs the s3_endpoint and bucket of the storage, in xcraft.toml"
        raise RemoteError(msg)
    if not (found := given or credentials(storage.s3_endpoint)):
        msg = (
            f"pushing needs the S3 credentials of {storage.s3_endpoint}: xcraft login, "
            "or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY"
        )
        raise RemoteError(msg)
    return _s3(storage.s3_endpoint, storage.region, found.key, found.secret, found.token)


def login(storage: Remote, given: Credentials) -> None:
    """Store the `given` credentials in the keyring, for the server of `storage`, once checked on its bucket."""
    import keyring  # noqa: PLC0415

    with writing(storage, f"access {storage.bucket}", given) as client:
        client.head_bucket(Bucket=storage.bucket)
    keyring.set_password(KEYRING, storage.s3_endpoint, f"{given.key}:{given.secret}")


def logout(endpoint: str) -> bool:
    """Remove the credentials of the server of `endpoint` from the keyring: whether it had them."""
    import keyring  # noqa: PLC0415
    from keyring.errors import PasswordDeleteError  # noqa: PLC0415

    try:
        keyring.delete_password(KEYRING, endpoint)
    except PasswordDeleteError:
        return False
    return True


@contextlib.contextmanager
def writing(storage: Remote, action: str, given: Credentials | None = None) -> Generator[S3Client]:
    """Return the S3 client of `storage`, with the `given` credentials, or else those of its server, reporting the S3
    errors of `action` as RemoteError.
    """
    client = _client(storage, given)
    try:
        yield client
    except Exception as e:
        # those of boto3 and botocore, imported with it, not those of xcraft
        from boto3.exceptions import Boto3Error  # noqa: PLC0415
        from botocore.exceptions import BotoCoreError, ClientError  # noqa: PLC0415

        if not isinstance(e, Boto3Error | BotoCoreError | ClientError):
            raise
        msg = f"cannot {action}: {e}"
        raise RemoteError(msg) from e


KEYS = f"{INTERNAL}/keys"
"""The public keys of the signed trees, by fingerprint, in the storage."""


MANIFEST = "manifest.asc"
"""The files of a tree in the storage, with their SHA-256, signed in clear, uploaded last: a tree without it is
incomplete. Its text is the path of its files, then a line by file, sorted: ``<sha256> <size> <file>``, or without
its size, ``<sha256>  <file>``, like sha256sum's, for the trees written without, which their downloads show the
progress of without a total.

The files of the trees made once, like the builds, are in a directory of the tree of their own, its generation, named
by the SHA-256 of what they are, see upload_tree(): uploads of other files, like those of the same build made on two
machines at once, never write over them, and whichever manifest is written last, its files are as it says. Those of
the trees updated in place, like the snapshots and the compiler caches, and those of older xcraft versions, are in
the tree itself."""


_checked: dict[tuple[str, str, frozenset[str]], tuple[str, dict[str, str], frozenset[str]] | None] = {}
"""The manifests checked, by storage, tree and trusted fingerprints, with the directory of their files, and the trusted
keys signing them, or None for the trees missing or not trusted, until written, or the next command."""


_sizes: dict[tuple[str, str], dict[str, int]] = {}
"""The sizes of the files of the manifests checked, by storage and tree, those their manifests have."""
_manifests: dict[tuple[str, str], bytes | None] = {}
"""The manifests downloaded, by storage and tree, or None for those missing, checked with other keys too: until
written, or the next command."""


_keys: dict[tuple[str, str], str | None] = {}
"""The public keys of the storages, by storage and fingerprint, or None for those they miss or are not."""


def _forget(storage: Remote, paths: list[str]) -> None:
    """Forget what was read of the manifests and keys of `paths`, which are written."""
    for path in paths:
        if path.startswith(f"{KEYS}/"):
            _keys.pop((storage.url, path.removeprefix(f"{KEYS}/").removesuffix(".asc")), None)
    trees = {path.rsplit("/", 1)[0] for path in paths if path.endswith(f"/{MANIFEST}")}
    for key in [k for k in _checked if k[0] == storage.url and k[1] in trees]:
        del _checked[key]
    for tree in trees:
        _manifests.pop((storage.url, tree), None)


def transfer(
    storage: Remote,
    files: Mapping[str, str | Path | Located],
    on_line: Callable[[str], None] = lambda _: None,
    *,
    requests: int = REQUESTS,
) -> None:
    """Write the paths of `files`, `requests` at once: copies of the paths of the storage, or of another bucket of the
    same S3 service, whatever its endpoint, which refuses them otherwise, or uploads of the local files.
    """
    _forget(storage, list(files))
    with writing(storage, f"write {len(files)} files") as s3:

        def write(dest: str, src: str | Path | Located) -> str:
            if isinstance(src, Path):
                log.debug("uploading %s to %s", src, _s3_url(storage, dest))
                if src.stat().st_size < SINGLE:  # without the machinery of the uploads in parts
                    s3.put_object(Bucket=storage.bucket, Key=dest, Body=src.read_bytes())
                else:
                    s3.upload_file(str(src), storage.bucket, dest)
            else:
                source = src if isinstance(src, Located) else Located(storage, src)
                log.debug("copying %s to %s", _s3_url(source.storage, source.path), _s3_url(storage, dest))
                s3.copy_object(
                    Bucket=storage.bucket, Key=dest, CopySource={"Bucket": source.storage.bucket, "Key": source.path}
                )
            return dest

        with thread_pool(requests) as pool:
            for dest in pool.map(write, files, files.values()):
                on_line(dest)


def upload(storage: Remote, path: str, file: Path) -> None:
    """Upload `file` as `path`, with the S3 credentials of the environment."""
    transfer(storage, {path: file})


INDEX = "index.html"
"""The page of a directory, which the storage serves for it, but does not make."""


def objects(s3: S3Client, bucket: str, prefix: str, *, below: bool) -> tuple[set[str], dict[str, Entry]]:
    """Return the subdirectories and files of `prefix`, or with `below`, all the files below it, but the pages."""
    log.debug("listing s3://%s/%s", bucket, prefix)
    paginator = s3.get_paginator("list_objects_v2")
    pages = (
        paginator.paginate(Bucket=bucket, Prefix=prefix)
        if below
        else paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/")
    )
    dirs, files = set(), {}
    for page in pages:
        # which S3 always gives, but its stubs do not require
        dirs |= {p["Prefix"].removeprefix(prefix).rstrip("/") for p in page.get("CommonPrefixes", [])}  # pyright: ignore[reportTypedDictNotRequiredAccess]
        files |= {
            o["Key"].removeprefix(prefix): (o["Size"], o["LastModified"])  # pyright: ignore[reportTypedDictNotRequiredAccess]
            for o in page.get("Contents", [])
            if o["Key"].rsplit("/", 1)[-1] != INDEX  # pyright: ignore[reportTypedDictNotRequiredAccess]
        }
    return dirs, files


def listing(storage: Remote, prefix: str) -> list[str]:
    """Return the files below the directory `prefix`, relative to it, but the pages of the directories, with the S3
    credentials, as the public reads cannot list.
    """
    with writing(storage, f"list {prefix}") as s3:
        return list(objects(s3, storage.bucket, prefix, below=True)[1])


def subdirectories(storage: Remote, prefix: str) -> set[str]:
    """Return the names of the subdirectories of the directory `prefix`, with the S3 credentials."""
    with writing(storage, f"list {prefix}") as s3:
        return objects(s3, storage.bucket, prefix, below=False)[0]


def delete(storage: Remote, paths: list[str]) -> None:
    """Delete `paths` from the storage."""
    for path in paths:
        log.debug("deleting %s", _s3_url(storage, path))
    _forget(storage, paths)
    with writing(storage, f"delete {len(paths)} files") as s3:
        for i in range(0, len(paths), 1000):  # the most S3 deletes at once
            deleted = s3.delete_objects(
                Bucket=storage.bucket, Delete={"Objects": [{"Key": p} for p in paths[i : i + 1000]]}
            )
            # those it could not delete, in a response of success, but those it did not have, like Garage reports them
            if errors := [e for e in deleted.get("Errors", []) if e.get("Code") != "NoSuchKey"]:
                msg = f"cannot delete {', '.join(f'{e.get("Key")}: {e.get("Message")}' for e in errors)}"
                raise RemoteError(msg)


def _in_tree(name: str) -> bool:
    """Return whether `name` is a path in a tree, written as it is, and not changed by the signature in clear, which
    ignores the spaces ending the lines.
    """
    path = PurePosixPath(name)
    inside = path.parts and not path.is_absolute() and ".." not in path.parts
    return bool(inside) and path.as_posix() == name == name.strip() and name.isprintable()


class TreeManifest(BaseModel):
    """The files of a tree of the remote storage, with their SHA-256."""

    files: dict[str, str]

    @field_validator("files")
    @classmethod
    def valid_files(cls, files: dict[str, str]) -> dict[str, str]:
        """Refuse the paths out of the tree, and what are not SHA-256."""
        for name, digest in files.items():
            if not _in_tree(name):
                msg = f"invalid tree path: {name}"
                raise ValueError(msg)
            if not re.fullmatch("[0-9a-f]{64}", digest):
                msg = f"invalid SHA-256: {name}"
                raise ValueError(msg)
        return files


def manifest_text(root: str, files: dict[str, str], sizes: dict[str, int] | None = None) -> str:
    """Return the text of a MANIFEST of `files`, in `root`, with the `sizes` of those it has, which it signs."""
    sizes = sizes or {}
    lines = (f"{files[n]} {sizes[n]} {n}\n" if n in sizes else f"{files[n]}  {n}\n" for n in sorted(files))
    return "".join([f"{root}\n", *lines])


def generation(prefix: str, files: dict[str, str]) -> str:
    """Return the directory of the files `files` of the tree `prefix`, made once: see MANIFEST."""
    return f"{prefix}/{hashlib.sha256(manifest_text(prefix, files).encode()).hexdigest()}"


def _parse(prefix: str, text: str) -> tuple[str, dict[str, str], dict[str, int]]:
    """Return the directory of the files of the text of the MANIFEST of `prefix`, those files, and the sizes of those
    it has, or raise ValueError.
    """
    root, *lines = text.removesuffix("\n").split("\n")
    entries = [re.fullmatch(r"([0-9a-f]{64})(?:  | ([0-9]+) )(.+)", line) for line in lines]
    if not re.fullmatch(rf"{re.escape(prefix)}(/[0-9a-f]{{64}})?", root) or not text.endswith("\n") or None in entries:
        msg = f"not the manifest of {prefix}"
        raise ValueError(msg)
    if len(files := {e[3]: e[1] for e in entries if e}) != len(lines):
        msg = f"files listed twice in the manifest of {prefix}"
        raise ValueError(msg)
    if root != prefix and root != generation(prefix, files):
        msg = f"not the generation of the files of the manifest of {prefix}"
        raise ValueError(msg)
    return root, TreeManifest(files=files).files, {e[3]: int(e[2]) for e in entries if e and e[2]}


_embargoed: dict[str, bool] = {}
"""Whether the checkout is on an embargo branch, by root, for the storages of the command."""


def forget() -> None:
    """Forget the manifests and keys read in the storages, and whether the checkout is on an embargo branch, for a new
    command.
    """
    _embargoed.clear()
    _checked.clear()
    _sizes.clear()
    _manifests.clear()
    _keys.clear()


def public_key(storage: Remote, fingerprint: str) -> str | None:
    """Return the public key `fingerprint` of the storage, downloaded once, or None when it has not that key.

    The file must hold that key only, and what is returned is gpg's export of it: the storage's writers could
    otherwise add their own keys, which the hosts importing it would trust too.
    """
    if (storage.url, fingerprint) not in _keys:
        with tempfile.TemporaryDirectory(prefix="xcraft-key-") as tmp:
            key, found, signer = Path(tmp) / "key.asc", None, Signer(key=fingerprint, gnupghome=Path(tmp))
            try:
                if download(storage, f"{KEYS}/{fingerprint}.asc", key):
                    lines = signer.gpg("--with-colons", "--show-keys", str(key)).splitlines()
                    primaries = [
                        b.split(":")[9] for a, b in itertools.pairwise(lines) if a[:4] == "pub:" and b[:4] == "fpr:"
                    ]
                    if primaries == [fingerprint]:
                        signer.gpg("--import", str(key))
                        found = signer.public_key()
            except SigningError:
                pass
        _keys[storage.url, fingerprint] = found
    return _keys[storage.url, fingerprint]


def _checked_manifest(
    storage: Remote, prefix: str, trusted: Signer | None, fingerprints: frozenset[str], text: bytes | None = None
) -> tuple[str, dict[str, str], frozenset[str]] | None:
    """Return the directory of the files of the MANIFEST of `prefix`, of the storage or the `text` given, those
    files, and the keys of `fingerprints` signing it, when one does.

    Only the text gpg verified is read, not what may be around its signed part.
    """
    with tempfile.TemporaryDirectory(prefix="xcraft-manifest-") as tmp:
        work = Path(tmp)
        manifest, payload = work / MANIFEST, work / "payload"
        if text is None and (storage.url, prefix) not in _manifests:
            found = download(storage, f"{prefix}/{MANIFEST}", manifest)
            _manifests[storage.url, prefix] = manifest.read_bytes() if found else None
        if (text := _manifests[storage.url, prefix] if text is None else text) is None:
            return None
        manifest.write_bytes(text)
        keyring = work / "keys"
        keyring.mkdir(mode=0o700)
        verifier = Signer(key="", gnupghome=keyring)
        keys = [k for fingerprint in storage.trusted_keys if (k := public_key(storage, fingerprint))]
        (work / "keys.asc").write_text("\n".join([*keys, *([trusted.public_key()] if trusted else [])]))
        try:
            if keys or trusted:
                verifier.gpg("--import", str(work / "keys.asc"))
            status = verifier.gpg("--status-fd", "1", "--output", str(payload), "--decrypt", str(manifest))
            root, files, _sizes[storage.url, prefix] = _parse(prefix, payload.read_text())
        except (SigningError, ValueError):
            log.warning("ignoring invalid remote tree %s", prefix)
            return None
    signers = frozenset(
        key
        for line in status.splitlines()
        if line.startswith("[GNUPG:] VALIDSIG ")  # with the signing key, then the primary one
        for key in (line.split()[2], line.split()[-1])
        if key in fingerprints
    )
    return (root, files, signers) if signers else None


def _manifest(
    storage: Remote, prefix: str, trusted: Signer | None, signer: str | None = None
) -> tuple[str, dict[str, str]] | None:
    """Return the directory of the files of the trusted tree `prefix`, and their SHA-256, signed by `signer`, with one,
    or None.
    """
    fingerprints = frozenset(storage.trusted_keys + ([trusted.key.upper()] if trusted else []))
    if not fingerprints:
        return None
    if (storage.url, prefix, fingerprints) not in _checked:
        _checked[storage.url, prefix, fingerprints] = _checked_manifest(storage, prefix, trusted, fingerprints)
    if not (checked := _checked[storage.url, prefix, fingerprints]) or signer not in (None, *checked[2]):
        return None
    return checked[0], dict(checked[1])


def unverified_manifest(storage: Remote, prefix: str) -> tuple[str, dict[str, str]] | None:
    """Return the directory of the files of the tree `prefix`, and their SHA-256, from its manifest, without checking
    its signature, or None: for the pruning of the storage, which a forged manifest can make remove anything, but only
    those who can write the storage can forge one, and remove anything themselves.
    """
    with tempfile.TemporaryDirectory(prefix="xcraft-manifest-") as tmp:
        if not download(storage, f"{prefix}/{MANIFEST}", manifest := Path(tmp) / MANIFEST):
            return None
        lines = manifest.read_text(errors="replace").split("\n")
    try:  # the text signed in clear, between the headers and the signature, its dashes escaped
        start, end = lines.index("") + 1, lines.index("-----BEGIN PGP SIGNATURE-----")
        root, files, _ = _parse(prefix, "".join(f"{line.removeprefix('- ')}\n" for line in lines[start:end]))
    except ValueError:
        return None
    return root, files


def checked_manifest(
    storage: Remote, prefix: str, text: bytes, *, trusted: Signer | None = None
) -> tuple[str, dict[str, str]] | None:
    """Return the directory of the files of the tree `prefix` of the storage, and their SHA-256, from the `text` of
    its manifest, like a copy of it has, when a key the storage trusts signs it: None otherwise.
    """
    fingerprints = frozenset(storage.trusted_keys + ([trusted.key.upper()] if trusted else []))
    return checked[:2] if (checked := _checked_manifest(storage, prefix, trusted, fingerprints, text)) else None


def manifest_bytes(storage: Remote, prefix: str) -> bytes | None:
    """Return the manifest of the tree `prefix` as it was read, and checked if it was, by read_tree(), or None."""
    return _manifests.get((storage.url, prefix))


def modified(storage: Remote, path: str) -> dt.datetime | None:
    """Return the date of the file `path` of the shared storage, its Last-Modified, or None when it does not have it."""
    import email.utils  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    url = _url(storage, path)
    log.debug("dating %s", url)
    try:
        if _pooled(url):
            response = _request("HEAD", url)
            response.release_conn()
            date = response.headers.get("Last-Modified")
        else:
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD")) as found:  # noqa: S310
                date = found.headers.get("Last-Modified")
    except OSError as e:
        _absent_or_raise(storage, path, e)
        return None
    if not date:
        msg = f"{url}: no Last-Modified"
        raise RemoteError(msg)
    return email.utils.parsedate_to_datetime(date)


def tree_exists(storage: Remote, prefix: str, *, trusted: Signer | None = None, signer: str | None = None) -> bool:
    """Return whether the storage has the complete tree `prefix`, signed by `signer`, with one."""
    return _manifest(storage, prefix, trusted, signer) is not None


def storages(project: Project) -> list[Remote]:
    """Return the storages, main, dev, then the private one, on an embargo branch only, each trusting the keys of all:
    a tree is as trusted in any.
    """
    from xcraft import buildid  # noqa: PLC0415, which imports what imports this module

    keys = sorted({key for storage in project.config.remote.values() for key in storage.trusted_keys})
    if "private" in project.config.remote and str(project.root) not in _embargoed:
        _embargoed[str(project.root)] = buildid.embargoed(project)
    names = ["main", "dev", *(["private"] if _embargoed.get(str(project.root)) else [])]
    return [
        storage.model_copy(update={"trusted_keys": keys})
        for name in names
        if (storage := project.config.remote.get(name))
    ]


def _own(project: Project) -> Signer | None:
    """Return the key of the command, or else the developer's, whose trees are trusted too."""
    return project.signer or dev_signer(project)


def _first[T](project: Project, attempt: Callable[[Remote], T]) -> T | None:
    """Return the first result of `attempt` on main, dev, then the private storage, that is not empty, or else raise
    the error of one, if any.
    """
    error = None
    for storage in storages(project):
        try:
            if result := attempt(storage):
                return result
        except RemoteError as e:
            error = e
    if error:
        raise error
    return None


def tree_available(project: Project, prefix: str, fingerprint: str | None = None) -> bool:
    """Return whether main, dev, or else the private storage, has the trusted tree `prefix`, signed by `fingerprint`,
    with one, from its manifest only.
    """
    trusted = _own(project)
    return bool(_first(project, lambda s: tree_exists(s, prefix, trusted=trusted, signer=fingerprint)))


def _total(storage: Remote, prefix: str, names: list[str]) -> int | None:
    """Return the size of the files `names` of the tree `prefix` checked, when its manifest has all of them."""
    sizes = _sizes.get((storage.url, prefix), {})
    return sum(sizes[n] for n in names) if all(n in sizes for n in names) else None


def download_tree(
    storage: Remote,
    prefix: str,
    dest: Path,
    on_line: Callable[[str], None] = lambda _: None,
    *,
    trusted: Signer | None = None,
    signer: str | None = None,
) -> bool:
    """Download the tree `prefix`, signed by `signer`, with one, as the new directory `dest`, and return whether the
    storage has it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    # next to it, to move it there
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".download-") as tmp:
        tree = Path(tmp) / "tree"
        if (found := _manifest(storage, prefix, trusted, signer)) is None:
            return False
        root, manifest = found
        tree.mkdir()
        progress = TreeProgress(on_line, len(manifest), _total(storage, prefix, list(manifest)))

        def fetch(name: str, digest: str) -> None:
            found = download(storage, f"{root}/{name}", tree / name, report=progress.report(name))
            if not found or sha256_of(tree / name) != digest:
                msg = f"{root}/{name} is missing or corrupted in the storage"
                raise RemoteError(msg)
            progress.done(name)

        with thread_pool(REQUESTS) as pool:
            list(pool.map(fetch, manifest, manifest.values()))
        try:
            tree.rename(dest)
        except OSError:
            if not dest.is_dir():  # but made meanwhile by another command, from the same tree
                raise
    return True


def fetch_tree(
    project: Project,
    prefix: str,
    dest: Path,
    on_line: Callable[[str], None] = lambda _: None,
    fingerprint: str | None = None,
) -> bool:
    """Download the trusted tree `prefix`, signed by `fingerprint`, with one, from main, dev, or else the private
    storage, as `dest`, its manifest checked before its files, and return whether one has it.
    """
    trusted = _own(project)
    return bool(_first(project, lambda s: download_tree(s, prefix, dest, on_line, trusted=trusted, signer=fingerprint)))


def update_tree(
    project: Project,
    prefix: str,
    dest: Path,
    wanted: Callable[[str, str], bool],
    on_line: Callable[[str], None] = lambda _: None,
) -> bool:
    """Download into the directory `dest`, MANY at once, the files of the trusted tree `prefix`, from main or dev, that
    `wanted` takes, by path and SHA-256, and return whether a storage has it. Each file is checked against the signed
    manifest, then renamed into `dest`: those missing, corrupted or failing to download are skipped.
    """
    found = _first(project, lambda s: (s, m) if (m := _manifest(s, prefix, _own(project))) is not None else None)
    if found is None:
        return False
    storage, (root, manifest) = found
    dest.mkdir(parents=True, exist_ok=True)
    # next to it, to rename them there
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=f".{dest.name}-") as tmp:
        names = [name for name, digest in manifest.items() if wanted(name, digest)]
        progress = TreeProgress(on_line, len(names), _total(storage, prefix, names))

        def fetch(name: str) -> None:
            part = Path(tmp) / name
            try:
                found = download(storage, f"{root}/{name}", part, report=progress.report(name))
            except RemoteError as e:  # one of many, which the others need not wait for
                log.warning("skipping %s/%s: %s", prefix, name, e)
                return
            finally:
                progress.done(name)
            if found and sha256_of(part) == manifest[name]:
                (dest / name).parent.mkdir(parents=True, exist_ok=True)
                part.rename(dest / name)

        with thread_pool(MANY) as pool:
            list(pool.map(fetch, names))
    return True


def required_signer(signer: Signer | None) -> Signer:
    """Return `signer`, which the uploads need to sign the manifests of their trees."""
    if signer is None:
        msg = "no key to sign uploads: run xcraft key create, configure [sign], or use --key"
        raise RemoteError(msg)
    return signer


def write_manifest(
    storage: Remote,
    prefix: str,
    manifest: dict[str, str],
    *,
    signer: Signer | None,
    root: str | None = None,
    sizes: dict[str, int] | None = None,
) -> None:
    """Write the manifest of the tree `prefix`, of its files in `root`, its generation, or else in the tree itself,
    with the `sizes` of those given, which completes it.
    """
    signer = required_signer(signer)
    TreeManifest(files=manifest)
    with tempfile.TemporaryDirectory(prefix="xcraft-sign-") as tmp:
        work = Path(tmp)
        payload, file = work / "payload", work / MANIFEST
        payload.write_text(manifest_text(root or prefix, manifest, sizes))
        signer.clearsign(payload, file)
        key = work / "key.asc"
        key.write_text(signer.public_key())
        upload(storage, f"{KEYS}/{signer.key}.asc", key)
        upload(storage, f"{prefix}/{MANIFEST}", file)
        _manifests[storage.url, prefix] = file.read_bytes()  # rather than downloaded again


def upload_tree(storage: Remote, prefix: str, src: Path, names: list[str], *, signer: Signer | None) -> dict[str, str]:
    """Upload the entries `names` of the directory `src` as the tree `prefix`, made once, in its generation of their
    files, and return their SHA-256: see MANIFEST.
    """
    required_signer(signer)
    files = sorted(f for name in names for f in [src / name, *(src / name).rglob("*")] if f.is_file())
    manifest = {f.relative_to(src).as_posix(): sha256_of(f) for f in files}
    root = generation(prefix, manifest)
    transfer(storage, {f"{root}/{name}": src / name for name in manifest})
    sizes = {name: (src / name).stat().st_size for name in manifest}
    write_manifest(storage, prefix, manifest, signer=signer, root=root, sizes=sizes)
    return manifest


def copy_tree(source: Remote, storage: Remote, prefix: str, *, signer: str) -> bool:
    """Copy the trusted tree `prefix` of `source`, signed by the key `signer`, to `storage`, another bucket of the same
    S3 service, server-side, as it is: its files, the public key of `signer`, then its manifest, which completes it.
    Return whether `source` has it.
    """
    root, files = read_tree(source, prefix, signer=signer)
    if not files:
        return False
    key = f"{KEYS}/{signer}.asc"
    transfer(
        storage, {f"{root}/{name}": Located(source, f"{root}/{name}") for name in files} | {key: Located(source, key)}
    )
    transfer(storage, {f"{prefix}/{MANIFEST}": Located(source, f"{prefix}/{MANIFEST}")})
    return True


def read_tree(
    storage: Remote, prefix: str, *, trusted: Signer | None = None, signer: str | None = None
) -> tuple[str, dict[str, str]]:
    """Return the directory of the files of the tree `prefix` in the storage, and their SHA-256, by path in the tree:
    none without its manifest, signed by `signer`, with one.
    """
    return _manifest(storage, prefix, trusted, signer) or (prefix, {})


def read_manifest(storage: Remote, prefix: str, *, trusted: Signer | None = None) -> dict[str, str]:
    """Return the SHA-256 of the files of the tree `prefix`, by path in it, or nothing without its manifest."""
    return read_tree(storage, prefix, trusted=trusted)[1]


Entry = tuple[int, dt.datetime]
"""Size and date of a file."""


CCACHE = f"{INTERNAL}/ccache"
"""The compiler caches, a tree by architecture and package, see xcraft.ccache."""


RESOLVED = f"{INTERNAL}/resolved"
"""The resolutions, a tree by architecture and key, see xcraft.resolution."""
