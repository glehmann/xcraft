"""Read public objects over HTTP(S) and use authenticated S3 for writes and private reads.
Keep internal objects under .xcraft/, apart from repos/ and isos/. Store builds as individual files so Garage
can copy them into published repositories without duplicating their data.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import email.message
import email.utils
import functools
import hashlib
import os
import secrets
import threading
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import quote, urlparse

from xcraft import branches, process
from xcraft.display import download_progress
from xcraft.process import log, thread_pool
from xcraft.project import INTERNAL

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping

    import urllib3
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import CopySourceTypeDef

    from xcraft.project import Project, Remote, StorageName


class Located(NamedTuple):
    """A file of another storage of the same S3 service, which the copies read server-side."""

    storage: Remote
    path: str


class RemoteError(RuntimeError):
    """Raised when the shared storage cannot be used."""


def _url(storage: Remote, path: str) -> str:
    return f"{storage.url.rstrip('/')}/{quote(path, safe="/!$&'()*+,;=:@^")}"


def _s3_url(storage: Remote, path: str) -> str:
    return f"s3://{storage.bucket}/{path}"


MANY = 64
"""The requests at once for the trees of many small files, like the compiler caches: the storage takes ~70ms to write
each, which more requests at once hide."""


@functools.cache
def _pool() -> urllib3.PoolManager:
    """Return the connections to the storages, reused: a new one takes several round trips, with TLS."""
    import urllib3  # noqa: PLC0415, imported once needed, not at each start, like the completions'

    return urllib3.PoolManager(maxsize=MANY, timeout=process.TIMEOUT)


def _pooled(url: str) -> bool:
    """Return whether `url` is requested through _pool(): not through a proxy, which only urllib knows."""
    parsed = urlparse(url)
    return parsed.scheme not in urllib.request.getproxies() or bool(urllib.request.proxy_bypass(parsed.hostname or ""))


def _request(method: str, url: str, headers: dict[str, str] | None = None) -> urllib3.BaseHTTPResponse:
    import urllib3  # noqa: PLC0415

    try:
        response = _pool().request(method, url, headers=headers, preload_content=False)
    except urllib3.exceptions.HTTPError as e:
        raise urllib.error.URLError(e) from e
    if response.status >= HTTPStatus.BAD_REQUEST:
        response.drain_conn()
        response.release_conn()
        raise urllib.error.HTTPError(url, response.status, response.reason or "", email.message.Message(), None)
    return response


def _absent_or_raise(storage: Remote, path: str, error: OSError) -> bool:
    if isinstance(error, urllib.error.HTTPError) and error.code == HTTPStatus.NOT_FOUND:
        return False
    msg = f"{_url(storage, path)}: {error}"
    raise RemoteError(msg) from error


def _read_privately[T](storage: Remote, path: str, read: Callable[[S3Client], T]) -> T | None:
    from botocore.exceptions import ClientError  # noqa: PLC0415

    log.debug("reading %s", _s3_url(storage, path))
    with writing(storage, f"read {path}") as s3:
        try:
            return read(s3)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey"):
                return None
            raise


def contents(storage: Remote, path: str) -> bytes | None:
    """Return the contents of `path` read through S3, rather than the cached public URL, or None."""
    from botocore.exceptions import ClientError  # noqa: PLC0415

    with writing(storage, f"read {path}") as s3:
        try:
            return s3.get_object(Bucket=storage.bucket, Key=path)["Body"].read()
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            raise


def byte_range(storage: Remote, path: str, start: int, end: int) -> bytes | None:
    """Return the bytes of `path` from `start` to `end`, like the header of a package: None without them all, or a
    storage answering with other bytes than those asked, like the whole file, which is never read.
    """
    size, wanted = end - start, f"bytes={start}-{end - 1}"
    answered = f"bytes {start}-{end - 1}/"
    if storage.private:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        def read(s3: S3Client) -> bytes | None:
            try:
                found = s3.get_object(Bucket=storage.bucket, Key=path, Range=wanted)
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") == "InvalidRange":
                    return None
                raise
            try:
                ranged = found.get("ContentRange", "").startswith(answered)
                return data if ranged and len(data := found["Body"].read(size + 1)) == size else None
            finally:
                found["Body"].close()

        return _read_privately(storage, path, read)
    import urllib3  # noqa: PLC0415

    url, headers = _url(storage, path), {"Range": wanted}
    try:
        if _pooled(url):
            response = _request("GET", url, headers)
        else:
            response = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=process.TIMEOUT)  # noqa: S310, a remote storage of xcraft.toml
    except OSError as e:
        if isinstance(e, urllib.error.HTTPError) and e.code == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
            return None
        _absent_or_raise(storage, path, e)
        return None
    try:
        ranged = response.status == HTTPStatus.PARTIAL_CONTENT
        ranged = ranged and (response.headers.get("Content-Range") or "").startswith(answered)
        return data if ranged and len(data := bytes(response.read(size + 1))) == size else None
    except (urllib3.exceptions.HTTPError, OSError) as e:  # like a connection broken in the middle
        msg = f"{url}: {e}"
        raise RemoteError(msg) from e
    finally:
        response.close()  # rather than read the rest of an answer of other bytes, like the whole file


def lost(storage: Remote, path: str, digest: str, *, unreadable: bool = False) -> bool:
    """Return whether the storage lost the contents of `path`: it has others, or none, or, with `unreadable`, fails to
    give them again and again while it answers about it. Read through S3 rather than the public URL, which may be
    cached. Raise a RemoteError when it cannot tell, as a storage fails to give what it has too, like with a node down.
    """
    from botocore.exceptions import ClientError, IncompleteReadError, ResponseStreamingError  # noqa: PLC0415

    with writing(storage, f"read {path}") as s3:
        for _ in range(3):
            try:
                found = hashlib.sha256()
                for chunk in s3.get_object(Bucket=storage.bucket, Key=path)["Body"].iter_chunks(_BLOCK):
                    found.update(chunk)
                return found.hexdigest() != digest
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                    return True
                if e.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != HTTPStatus.INTERNAL_SERVER_ERROR:
                    raise
                break  # tried again by boto3 already
            except (IncompleteReadError, ResponseStreamingError):
                pass
        s3.head_object(Bucket=storage.bucket, Key=path)
    if not unreadable:
        msg = f"the storage lists {path} but fails to return it. It is lost, or the failure is temporary: try again."
        raise RemoteError(msg)
    return True


def exists(storage: Remote, path: str) -> bool:
    """Return whether the shared storage has `path`."""
    if storage.private:
        return _read_privately(storage, path, lambda s3: s3.head_object(Bucket=storage.bucket, Key=path)) is not None
    url = _url(storage, path)
    log.debug("checking %s", url)
    try:
        if _pooled(url):
            _request("HEAD", url).release_conn()
        else:
            urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=process.TIMEOUT).close()  # noqa: S310, a remote storage of xcraft.toml
    except OSError as e:
        return _absent_or_raise(storage, path, e)
    return True


REQUESTS = 16
"""The requests at once to the storage: the time of small ones is in their round trips."""


UPLOAD_PARTS = 4
"""The parts of a large file uploaded at once: REQUESTS files uploaded at once use the connections of a client, MANY."""


SINGLE = 8 * 2**20
"""The size of the files uploaded in one request rather than in parts: those smaller than boto3's parts."""


def existing(storage: Remote, paths: list[str]) -> set[str]:
    """Return the `paths` the shared storage has, asked concurrently."""
    with thread_pool(REQUESTS) as pool:
        return {path for path, found in zip(paths, pool.map(lambda p: exists(storage, p), paths), strict=True) if found}


_BLOCK = 1 << 16


def _get(url: str, dest: Path, report: Callable[[int, int, int], None]) -> None:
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
    """Download `path` to `dest`, its progress given to `on_line`, or to the urlretrieve hook `report`, and return
    whether the storage has it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    # of its own, not another file of the directory, like one of a tree named so
    part = dest.with_name(f".{dest.name}.{secrets.token_hex(8)}.part")
    if storage.private:
        if not _read_privately(storage, path, lambda s3: s3.download_file(storage.bucket, path, str(part)) or True):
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


_making = threading.Lock()
"""Held while a client is made: the default session of boto3 is not thread-safe then, unlike its clients."""


@functools.cache
def _s3(endpoint: str, region: str, access_key: str, secret_key: str, session_token: str) -> S3Client:
    """Return the client of the storage, made once: a new one opens new connections."""
    import boto3  # noqa: PLC0415, only for the writes, and slow to import
    from botocore.config import Config  # noqa: PLC0415

    with _making:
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
"""The service of the S3 credentials in the keyring: a key has its rights on several buckets, like writing dev and
reading main, for the server-side copies, and the remotes sharing it name it the same."""


class Credentials(NamedTuple):
    """S3 credentials, and where they come from: the environment or the keyring."""

    key: str
    secret: str
    token: str = ""
    source: str = "keyring"


def credentials(name: str) -> Credentials | None:
    """Return the S3 credentials `name`: of the environment, or else of the keyring, if any."""
    if (key := os.environ.get("AWS_ACCESS_KEY_ID")) and (secret := os.environ.get("AWS_SECRET_ACCESS_KEY")):
        return Credentials(key, secret, os.environ.get("AWS_SESSION_TOKEN", ""), "environment")
    import keyring  # noqa: PLC0415, slow to import
    from keyring.errors import KeyringError  # noqa: PLC0415

    try:
        stored = keyring.get_password(KEYRING, name)
    except KeyringError as e:  # like without a Secret Service, over SSH
        log.debug("no keyring: %s", e)
        return None
    return Credentials(*stored.split(":", 1)) if stored and ":" in stored else None


def _client(storage: Remote, action: str, given: Credentials | None = None) -> S3Client:
    if not (storage.s3_endpoint and storage.bucket):
        msg = f"the storage has no s3_endpoint or bucket in xcraft.toml, so it's impossible to {action}"
        raise RemoteError(msg)
    if not (found := given or credentials(storage.credentials_name)):
        msg = (
            f"the S3 credentials '{storage.credentials_name}' are missing, so it's impossible to {action} in "
            f"{storage.bucket}: run xcraft login, or set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY"
        )
        raise RemoteError(msg)
    return _s3(storage.s3_endpoint, storage.region, found.key, found.secret, found.token)


def readable(storage: Remote, given: Credentials) -> bool:
    """Return whether the `given` credentials can read the bucket of `storage`."""
    try:
        with writing(storage, f"access {storage.bucket}", given) as client:
            client.head_bucket(Bucket=storage.bucket)
    except RemoteError:
        return False
    return True


def login(storage: Remote, given: Credentials) -> None:
    """Store the `given` credentials in the keyring under the name of those of `storage`, once checked."""
    import keyring  # noqa: PLC0415

    with writing(storage, f"access {storage.bucket}", given) as client:
        client.head_bucket(Bucket=storage.bucket)
    keyring.set_password(KEYRING, storage.credentials_name, f"{given.key}:{given.secret}")


def logout(name: str) -> bool:
    """Remove the credentials `name` from the keyring, and return whether it had them."""
    import keyring  # noqa: PLC0415
    from keyring.errors import PasswordDeleteError  # noqa: PLC0415

    try:
        keyring.delete_password(KEYRING, name)
    except PasswordDeleteError:
        return False
    return True


@contextlib.contextmanager
def writing(storage: Remote, action: str, given: Credentials | None = None) -> Generator[S3Client]:
    """Return the S3 client of `storage`, reporting the S3 errors of `action` as RemoteError."""
    client = _client(storage, action, given)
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


on_write: list[Callable[[Remote, list[str]], None]] = []
"""What forgets what was read of the paths written to a storage, like the manifests of xcraft.storage.trees."""


def _etag(source: Located, storage: Remote) -> str:
    """Return the ETag of `source` read through the S3 service of its storage, with its credentials or those of
    `storage`, which reach both buckets on the same service.
    """
    given = credentials(source.storage.credentials_name) or credentials(storage.credentials_name)
    with writing(source.storage, f"read {source.path}", given) as s3:
        return s3.head_object(Bucket=source.storage.bucket, Key=source.path)["ETag"]


def transfer(
    storage: Remote,
    files: Mapping[str, str | Path | Located],
    on_line: Callable[[str], None] = lambda _: None,
    *,
    requests: int | None = None,
    moved: Callable[[int], None] | None = None,
) -> None:
    """Write the paths of `files`, `requests` at once: copies of files of the storage or of another bucket of the same
    service, or uploads of local files with their SHA-256, which the storage checks, refusing the data altered on the
    way. The bytes uploaded are given to `moved` as they go. By default, MANY at once for copies only, whose time is in
    the storage, and REQUESTS with uploads, whose large files go in parts, UPLOAD_PARTS at once.

    A copy from a storage of another endpoint is of the ETag read through that storage's service: another service would
    read its own bucket of the same name.
    """
    from boto3.s3.transfer import TransferConfig  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415

    uploads = any(isinstance(src, Path) for src in files.values())
    for hook in on_write:
        hook(storage, list(files))
    with writing(storage, f"write {len(files)} files") as s3:

        def write(dest: str, src: str | Path | Located) -> str:
            if isinstance(src, Path):
                log.debug("uploading %s to %s", src, _s3_url(storage, dest))
                if (size := src.stat().st_size) < SINGLE:  # without the machinery of the uploads in parts
                    s3.put_object(Bucket=storage.bucket, Key=dest, Body=src.read_bytes(), ChecksumAlgorithm="SHA256")
                    if moved:
                        moved(size)
                else:
                    s3.upload_file(
                        str(src),
                        storage.bucket,
                        dest,
                        ExtraArgs={"ChecksumAlgorithm": "SHA256"},
                        Callback=moved,
                        Config=TransferConfig(max_concurrency=UPLOAD_PARTS),
                    )
            else:
                source = src if isinstance(src, Located) else Located(storage, src)
                log.debug("copying %s to %s", _s3_url(source.storage, source.path), _s3_url(storage, dest))
                copied: CopySourceTypeDef = {"Bucket": source.storage.bucket, "Key": source.path}
                if source.storage.s3_endpoint == storage.s3_endpoint:
                    s3.copy_object(Bucket=storage.bucket, Key=dest, CopySource=copied)
                    return dest
                try:
                    s3.copy_object(
                        Bucket=storage.bucket, Key=dest, CopySource=copied, CopySourceIfMatch=_etag(source, storage)
                    )
                except ClientError as e:
                    if e.response.get("Error", {}).get("Code") != "PreconditionFailed":
                        raise
                    msg = (
                        f"the ETag of {source.path} read from {source.storage.s3_endpoint} doesn't match at "
                        f"{storage.s3_endpoint}, so it can't be copied from {source.storage.bucket} to "
                        f"{storage.bucket}"
                    )
                    raise RemoteError(msg) from e
            return dest

        with thread_pool(requests or (REQUESTS if uploads else MANY)) as pool:
            for dest in pool.map(write, files, files.values()):
                on_line(dest)


def upload(storage: Remote, path: str, file: Path) -> None:
    """Upload `file` as `path`, with the S3 credentials of the environment."""
    transfer(storage, {path: file})


INDEX = "index.html"
"""The page of a directory, which the storage serves for it, but does not make."""


def objects(s3: S3Client, bucket: str, prefix: str, *, below: bool) -> tuple[set[str], dict[str, Entry]]:
    """Return the subdirectories and files of `prefix`, or all the files below it with `below`, but the pages."""
    log.debug("listing s3://%s/%s", bucket, prefix)
    paginator = s3.get_paginator("list_objects_v2")
    pages = (
        paginator.paginate(Bucket=bucket, Prefix=prefix)
        if below
        else paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/")
    )
    dirs: set[str] = set()
    files: dict[str, tuple[int, dt.datetime]] = {}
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
    """Return the files below the directory `prefix`, relative to it, but the pages, with the S3 credentials, as the
    public reads cannot list.
    """
    with writing(storage, f"list {prefix}") as s3:
        return list(objects(s3, storage.bucket, prefix, below=True)[1])


def subdirectories(storage: Remote, prefix: str) -> set[str]:
    """Return the subdirectories of `prefix`, with the S3 credentials."""
    with writing(storage, f"list {prefix}") as s3:
        return objects(s3, storage.bucket, prefix, below=False)[0]


def delete(storage: Remote, paths: list[str]) -> None:
    """Delete `paths` from the storage."""
    for path in paths:
        log.debug("deleting %s", _s3_url(storage, path))
    for hook in on_write:
        hook(storage, paths)
    with writing(storage, f"delete {len(paths)} files") as s3:
        for i in range(0, len(paths), 1000):  # the most S3 deletes at once
            deleted = s3.delete_objects(
                Bucket=storage.bucket, Delete={"Objects": [{"Key": p} for p in paths[i : i + 1000]]}
            )
            # those it could not delete, in a response of success, but those it did not have, like Garage reports them
            if errors := [e for e in deleted.get("Errors", []) if e.get("Code") != "NoSuchKey"]:
                msg = f"cannot delete {', '.join(f'{e.get("Key")}: {e.get("Message")}' for e in errors)}"
                raise RemoteError(msg)


class Unfinished(NamedTuple):
    """An upload in parts neither completed nor cancelled, whose parts the storage keeps, unlisted."""

    path: str
    upload_id: str


def unfinished_uploads(storage: Remote, before: dt.datetime) -> list[Unfinished]:
    """Return the uploads unfinished, started before `before`: those after may be running."""
    with writing(storage, "list the unfinished uploads") as s3:
        return [
            Unfinished(u["Key"], u["UploadId"])  # pyright: ignore[reportTypedDictNotRequiredAccess]
            for page in s3.get_paginator("list_multipart_uploads").paginate(Bucket=storage.bucket)
            for u in page.get("Uploads", [])
            if u["Initiated"] < before  # pyright: ignore[reportTypedDictNotRequiredAccess]
        ]


def cancel(storage: Remote, uploads: Iterable[Unfinished]) -> None:
    """Cancel the unfinished `uploads`, which removes their parts, but those gone meanwhile."""
    for path, upload_id in uploads:
        log.debug("cancelling the upload to %s", _s3_url(storage, path))
        with writing(storage, f"cancel the upload to {path}") as s3, contextlib.suppress(s3.exceptions.NoSuchUpload):
            s3.abort_multipart_upload(Bucket=storage.bucket, Key=path, UploadId=upload_id)


def modified(storage: Remote, path: str) -> dt.datetime | None:
    """Return the Last-Modified of `path`, or None when the storage does not have it."""
    if storage.private:
        return _read_privately(
            storage, path, lambda s3: s3.head_object(Bucket=storage.bucket, Key=path)["LastModified"]
        )
    url = _url(storage, path)
    log.debug("getting the date of %s", url)
    try:
        if _pooled(url):
            response = _request("HEAD", url)
            response.release_conn()
            date = response.headers.get("Last-Modified")
        else:
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=process.TIMEOUT) as found:  # noqa: S310, a remote storage of xcraft.toml
                date = found.headers.get("Last-Modified")
    except OSError as e:
        _absent_or_raise(storage, path, e)
        return None
    if not date:
        msg = f"{url}: no Last-Modified"
        raise RemoteError(msg)
    return email.utils.parsedate_to_datetime(date)


_embargoed: dict[str, bool] = {}
"""Whether the checkout is on an embargo branch, by root."""


def forget() -> None:
    """Forget whether the checkout is on an embargo branch, for a new command."""
    _embargoed.clear()


def trusting(project: Project, name: StorageName, storage: Remote) -> Remote:
    """Return `storage` with the keys its trees are trusted signed with: those of all the storages for the builds, as
    trusted in any, or else its own.
    """
    if name not in ("main", "dev", "private"):
        return storage
    keys = sorted({key for each in project.config.remote.values() for key in each.trusted_keys})
    return storage.model_copy(update={"trusted_keys": keys})


def storages(project: Project) -> list[Remote]:
    """Return the storages, main, dev, then the private one, on an embargo branch only, see trusting()."""
    if "private" in project.config.remote and str(project.root) not in _embargoed:
        _embargoed[str(project.root)] = bool(branches.embargoed(project))
    names = ["main", "dev", *(["private"] if _embargoed.get(str(project.root)) else [])]
    return [trusting(project, name, storage) for name in names if (storage := project.config.remote.get(name))]


def named_storage(project: Project, name: StorageName, *, write: bool = True, remove: bool = False) -> Remote:
    """Return the storage `name`, to `write` to it, or only `remove` from it: only the private one on an embargo branch,
    for nothing under embargo to go to the others. Raise a RemoteError otherwise, or when the project has no such
    storage.
    """
    if write and name != "private":
        if embargoed := branches.embargoed(project):
            msg = f"on an embargo branch, nothing goes to the {name} remote storage. Use --to private."
            raise RemoteError(msg)
        if embargoed is None and not remove:
            msg = (
                f"whether the checkout is under embargo is unknown, so nothing can go to the {name} remote storage: "
                "fetch master or a version branch from origin, and the history since the checkout forked from it"
            )
            raise RemoteError(msg)
    if not (found := project.config.remote.get(name)):
        msg = f"no {name} remote storage: see [remote.{name}] in xcraft.toml"
        raise RemoteError(msg)
    return found


Entry = tuple[int, dt.datetime]
"""Size and date of a file."""


CCACHE = f"{INTERNAL}/ccache"
"""The compiler caches, a tree by release, architecture and package, see xcraft.builds.ccache."""


RESOLVED = f"{INTERNAL}/resolved"
"""The resolutions, a tree by architecture and key, see xcraft.buildenv.resolution."""
