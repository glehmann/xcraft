"""The remote storage, with a Garage server, which serves the public reads with its website endpoint: what is pushed
to it and fetched from it, whom it trusts, and its pages.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import http.client
import http.server
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

import keyring
import keyring.core
import pytest
from keyring.backend import KeyringBackend
from keyring.compat import properties
from keyring.errors import PasswordDeleteError

from tests import (
    ARCH,
    PLATFORM,
    REMOTE,
    S3_PORT,
    STAGE,
    WEB,
    WEB_PORT,
    cache_image,
    commit_base,
    copy_project,
    edit,
    free_port,
    garage,
    git,
    needs_toyrun,
    needs_xtool,
    page,
    pushed_iso,
    results,
    runner,
    toypayloads,
    unsigned,
    write_spec,
    xcraft,
)  # fmt: skip
from xcraft.__main__ import app
from xcraft.buildenv import container, image_copy, pinned, repodata, resolution, upstream_copy
from xcraft.buildenv.lock import load_lock
from xcraft.builds import ccache
from xcraft.builds.cache import build_path, cache_keys, signed_build_dir, write_build_manifest
from xcraft.builds.rpmbuild import prepare_tree
from xcraft.distribution import upload, upstream_signed, verify
from xcraft.distribution.iso import SIGNATURE, IsoRequest, checkout_iso, fetch_isos, iso_key, iso_path
from xcraft.distribution.pushing import copy_packages
from xcraft.machines import builders
from xcraft.packaging.sources import SourceError, cache_source, refetchable_sources, source_path, write_manifest
from xcraft.process import sha256_of
from xcraft.project import Project, Remote
from xcraft.signing import KEY_FILE, Signer, create_dev_key, dev_signer, key_signer, release_signer
from xcraft.storage import pages, remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping


@pytest.fixture
def root(storage_root: Path) -> Path:
    return storage_root


def should_fetch_pushed_isos_without_preparing_the_checkout(root: Path, tmp_path: Path) -> None:
    project = Project.find()
    signer, image, tree = pushed_iso(project, tmp_path)
    metadata = (tree / "image.json").read_text()
    shutil.rmtree(project.state / "cache")
    # but the metadata of its entry in the cache, without its image, like deleted by hand
    tree.mkdir(parents=True)
    (tree / "image.json").write_text(metadata)
    # No snapshot, RPMs, prepared container state or signing operations are needed to fetch the image.
    project.frozen = True
    assert checkout_iso(project, IsoRequest(signer=signer)).read_bytes() == image.read_bytes()
    assert tree.exists()
    # a checkout signing with another key, like the developer's, gets it rather than making it, the file of its cache
    # rather than a copy
    assert checkout_iso(project, IsoRequest(signer=Signer("0" * 40), published=True)).samefile(tree / "image.iso")
    # offline too, with the public key of the keyring of [sign]
    config = root / "xcraft.toml"
    text = config.read_text()
    config.write_text(re.sub(r'^url = ".*"$', 'url = "http://localhost:1"', text, flags=re.MULTILINE))
    trees.forget()
    offline = Project.find()
    offline.frozen = True
    assert checkout_iso(offline, IsoRequest(signer=Signer("0" * 40), published=True)).samefile(tree / "image.iso")
    config.write_text(text)
    # its signature checked with the public key of the storage trusting it: not when damaged
    (tree / SIGNATURE).write_text("damaged")
    with pytest.raises(RuntimeError, match="has no valid signature by"):
        checkout_iso(project, IsoRequest(signer=Signer("0" * 40), published=True))
    assert not (project.state / "publish").exists()
    assert not (project.state / "cache/builds").exists()


def should_take_the_iso_ci_published_rather_than_make_it_on_the_builder(
    root: Path, builder: Path, build_environment: Path, tmp_path: Path
) -> None:
    project = Project.find()
    signer, image, tree = pushed_iso(project, tmp_path)
    shutil.rmtree(tree)
    # of a developer, without the key of CI
    (root / "xcraft.toml").write_text(unsigned((root / "xcraft.toml").read_text()))
    # fetched here, rather than by the builder
    code, output = xcraft("iso")
    assert code == 0, output
    assert (tree / "image.iso").read_bytes() == image.read_bytes()
    assert not (builder / builders.ROOT).exists()
    # but in the cache of the builder only, like when the storage lost it: copied back from there, under its key
    storage = project.config.remote["dev"]
    directory, _ = trees.read_tree(storage, iso_path(project, tree.name), trusted=signer)
    remote.delete(storage, [f"{directory}/image.iso"])
    copy = builder / builders.ROOT / project.id
    copy_project(copy, build_environment)
    (there := copy / ".xcraft/cache/isos" / project.arch).mkdir(parents=True)
    shutil.move(tree, there / tree.name)
    trees.forget()
    code, output = xcraft("iso")
    assert code == 0, output
    assert (tree / "image.iso").read_bytes() == image.read_bytes()


def _source_archive(root: Path, tmp_path: Path) -> tuple[Path, str]:
    """Return a new source archive of trivial, in the source cache and its manifest, and its SHA-256."""
    archive = tmp_path / f"trivial-{secrets.token_hex(4)}.tar.gz"
    archive.write_text(archive.name)
    digest = cache_source(Project.find().source_cache, archive)
    write_manifest(root / "base/trivial/sources", {archive.name: digest})
    return archive, digest


def should_push_the_source_archives_missing_from_the_storage(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    archive, digest = _source_archive(root, tmp_path)
    cache = Project.find().source_cache
    code, output = xcraft("push", "sources", "--check", "--to", "main")
    assert code == 1
    assert f"✗ {archive.name} is not in the remote storage" in output
    with caplog.at_level(logging.DEBUG, logger="xcraft"):  # what xcraft --debug shows
        assert xcraft("push", "sources")[1].endswith("1 pushed, 0 already in the remote storage\n")
    assert (
        f"uploading {cache / digest / archive.name} to s3://xcraft-dev/.xcraft/sources/{digest}/{archive.name}"
        in caplog.messages
    )
    assert xcraft("push", "sources", "--check", "--to", "main")[0] == 1
    shutil.rmtree(cache)
    assert (prepare_tree(Project.find(), "trivial") / "SOURCES" / archive.name).read_text() == archive.name
    assert xcraft("push", "--to", "main")[0] == 1  # sources are uploaded before reporting the missing builds
    assert xcraft("push", "sources", "--check", "--to", "main") == (0, "1 archives in the remote storage, 0 missing\n")


def should_download_the_pushed_source_archives(root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    archive, digest = _source_archive(root, tmp_path)
    assert xcraft("push", "sources", "--to", "main")[0] == 0
    cache = Project.find().source_cache
    # a fresh checkout downloads it
    shutil.rmtree(cache)
    assert (prepare_tree(Project.find(), "trivial") / "SOURCES" / archive.name).read_text() == archive.name
    opened = []
    for fd in Path("/proc/self/fd").iterdir():
        with contextlib.suppress(OSError):  # the one listing them, closed since
            opened.append(str(fd.readlink()))
    assert not [path for path in opened if archive.name in path]  # closed, once downloaded
    shutil.rmtree(cache)
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        assert xcraft("fetch", "sources") == (0, "all the source archives are in the source cache\n")
    assert any(m.startswith(f"downloading {WEB}/.xcraft/sources/{digest}/") for m in caplog.messages)
    assert (cache / digest / archive.name).read_text() == archive.name


def should_tell_the_source_archives_the_storages_can_give_again(root: Path, tmp_path: Path) -> None:
    archive, digest = _source_archive(root, tmp_path)
    assert xcraft("push", "sources")[0] == 0
    cache = Project.find().source_cache
    (local := tmp_path / "local.tar.gz").write_text("only here")
    pushed, unpushed = cache / digest, cache / cache_source(cache, local)
    assert refetchable_sources(Project.find(), [pushed, unpushed]) == [pushed]
    # nor with another file, like a download in progress
    (part := pushed / f".{archive.name}.1234.part").write_text("")
    assert refetchable_sources(Project.find(), [pushed]) == []
    part.unlink()
    # nor when the storage can't be reached
    config = root / "xcraft.toml"
    config.write_text(re.sub(r'^url = ".*"$', 'url = "http://localhost:1"', config.read_text(), flags=re.MULTILINE))
    assert refetchable_sources(Project.find(), [pushed]) == []


def should_check_the_downloaded_source_archives(root: Path, tmp_path: Path) -> None:
    archive, digest = _source_archive(root, tmp_path)
    assert xcraft("push", "sources")[0] == 0
    assert xcraft("push", "sources", "--to", "main")[0] == 0
    cache = Project.find().source_cache
    shutil.rmtree(cache)
    storage = Project.find().config.remote.get("main")
    assert storage
    remote.upload(storage, source_path(archive.name, digest), root / "xcraft.toml")
    # the copy of dev rather than the corrupted one of main
    assert (prepare_tree(Project.find(), "trivial") / "SOURCES" / archive.name).read_text() == archive.name
    shutil.rmtree(cache)
    remote.upload(Project.find().config.remote["dev"], source_path(archive.name, digest), root / "xcraft.toml")
    with pytest.raises(SourceError, match="does not match the SHA-256 of the manifest"):
        prepare_tree(Project.find(), "trivial")


def should_push_only_the_source_archives_no_url_serves_when_asked(root: Path, tmp_path: Path) -> None:
    fetched, made = (tmp_path / f"{name}-{secrets.token_hex(4)}.tar.gz" for name in ("fetched", "made"))
    for path in (fetched, made):
        path.write_text(path.name)
        cache_source(Project.find().source_cache, path)
    write_manifest(root / "base/trivial/sources", {path.name: sha256_of(path) for path in (fetched, made)})
    spec = root / "base/trivial/trivial.spec"
    sources = f"Source0: file://{fetched}\nSource1: {made.name}"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", f"BuildArch: noarch\n{sources}"))
    assert xcraft("push", "sources", "--check", "--unfetchable") == (
        1,
        f"✗ {made.name} is not in the remote storage\n0 archives in the remote storage, 1 missing\n",
    )
    code, output = xcraft("push", "sources", "--unfetchable")
    assert code == 0, output
    assert output.endswith("1 pushed, 0 already in the remote storage\n"), output
    assert xcraft("push", "sources", "--check", "--unfetchable") == (0, "1 archives in the remote storage, 0 missing\n")
    # the builds download the other one from its URL
    code, output = xcraft("push", "sources", "--check")
    assert code == 1
    assert f"✗ {fetched.name} is not in the remote storage" in output
    # but for a package whose spec has no URL for it: its builds read the URLs of their own spec only
    write_manifest(root / "base/with-deps/sources", {fetched.name: sha256_of(fetched)})
    other = root / "base/with-deps/with-deps.spec"
    other.write_text(other.read_text().replace("BuildArch: noarch", f"BuildArch: noarch\nSource0: {fetched.name}"))
    code, output = xcraft("push", "sources", "--check", "--unfetchable")
    assert code == 1
    assert f"✗ {fetched.name} is not in the remote storage" in output


def should_not_push_the_source_archives_the_main_storage_has(root: Path, tmp_path: Path) -> None:
    archive = tmp_path / f"trivial-{secrets.token_hex(4)}.tar.gz"
    archive.write_text(archive.name)
    cache_source(Project.find().source_cache, archive)
    write_manifest(root / "base/trivial/sources", {archive.name: sha256_of(archive)})
    code, output = xcraft("push", "sources", "--to", "main")
    assert code == 0, output
    assert xcraft("push", "sources", "--check") == (0, "1 archives in the remote storage, 0 missing\n")
    code, output = xcraft("push", "sources")
    assert code == 0, output
    assert output.endswith("0 pushed, 1 already in the remote storage\n"), output


def should_download_source_archives_from_the_urls_of_the_spec_and_report_those_failing(
    root: Path, tmp_path: Path
) -> None:
    archive, extra = (tmp_path / f"{name}-{secrets.token_hex(4)}.tar.gz" for name in ("trivial", "extra"))
    for path in (archive, extra):
        path.write_text(path.name)
    write_manifest(root / "base/trivial/sources", {path.name: sha256_of(path) for path in (archive, extra)})
    spec = root / "base/trivial/trivial.spec"
    sources = f"Source0: file://{archive}\nSource1: file://{extra}"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", f"BuildArch: noarch\n{sources}"))
    assert xcraft("fetch", "sources", "trivial") == (0, "all the source archives are in the source cache\n")
    for path in (archive, extra):  # Source1's too
        assert (Project.find().source_cache / sha256_of(path) / path.name).read_text() == path.name
    shutil.rmtree(Project.find().source_cache)
    code, output = xcraft("push", "--to", "main")
    assert code == 1
    assert "not in the source cache" in output
    assert xcraft("fetch", "sources", "trivial")[0] == 0
    code, output = xcraft("push", "--to", "main")
    assert code == 1, output
    assert "2 pushed, 0 already in the remote storage" in output
    assert xcraft("push", "sources", "trivial", "--check", "--to", "main") == (
        0,
        "2 archives in the remote storage, 0 missing\n",
    )
    # checked too
    write_manifest(root / "base/trivial/sources", {archive.name: "0" * 64})
    code, output = xcraft("fetch", "sources", "trivial")
    assert code == 1
    assert f"{archive.name} from file://{archive} does not match the SHA-256 of the manifest" in output
    # a download failing, for the package only
    spec.write_text(
        spec.read_text().replace(f"Source0: file://{archive}", f"Source0: file://{tmp_path}/gone/{archive.name}")
    )
    code, output = xcraft("fetch", "sources")
    assert code == 1
    assert f"✗ trivial: {archive.name} is not in the source cache, and cannot be downloaded: " in output
    # found nowhere, without a directory left in the cache
    spec.write_text(
        spec.read_text().replace(f"Source0: file://{tmp_path}/gone/{archive.name}", "Source0: other.tar.gz")
    )
    code, output = xcraft("fetch")
    assert code == 1
    assert output.endswith(
        f"✗ trivial: {archive.name} found nowhere: not in the remote storage, nor at a URL of the spec\n"
    )
    assert not (Project.find().source_cache / ("0" * 64)).exists()


def should_fail_when_the_storage_reports_files_not_deleted(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = Project.find().config.remote["main"]
    with remote.s3_client(storage, "delete") as s3:
        # in a response of success, which no storage gives on purpose
        error = {"Key": "file", "Code": "InternalError", "Message": "We encountered an internal error"}
        monkeypatch.setattr(s3, "delete_objects", lambda **_: {"Deleted": [], "Errors": [error]})
    with pytest.raises(remote.RemoteError, match="cannot delete file: We encountered an internal error"):
        remote.delete(storage, ["file"])


def should_upload_with_their_sha256_which_the_storage_checks(root: Path, tmp_path: Path) -> None:
    storage = Project.find().config.remote["main"]
    small, large = tmp_path / "small", tmp_path / "large"
    small.write_bytes(b"small file")
    large.write_bytes(secrets.token_bytes(remote.SINGLE + 1))  # in parts
    prefix = f"checked/{secrets.token_hex(4)}"
    remote.transfer(storage, {f"{prefix}/small": small, f"{prefix}/large": large})
    with remote.s3_client(storage, "check") as s3:
        for name in ("small", "large"):
            head = s3.head_object(Bucket=storage.bucket, Key=f"{prefix}/{name}", ChecksumMode="ENABLED")
            assert head.get("ChecksumSHA256"), head
        # what does not match its SHA-256 is refused
        with pytest.raises(Exception, match=r"(?i)checksum|digest"):
            s3.put_object(Bucket=storage.bucket, Key=f"{prefix}/bad", Body=b"data", ChecksumSHA256="A" * 43 + "=")


def should_complete_on_a_retry_the_tree_whose_upload_failed(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = Project.find().config.remote["main"]
    src = tmp_path / "tree"
    src.mkdir()
    for name in ("a", "b"):
        (src / name).write_text(name)
    prefix = f"builds/failing/{secrets.token_hex(4)}"
    signer = release_signer(Project.find())
    assert signer
    transfer = remote.transfer

    def failing(
        storage: Remote, files: Mapping[str, str | Path | remote.Located], *args: object, **kwargs: object
    ) -> None:
        # one file written, then the storage fails, like when its disk is full
        transfer(storage, dict(list(files.items())[:1]))
        msg = "cannot write: No space left on device"
        raise remote.RemoteError(msg)

    monkeypatch.setattr(remote, "transfer", failing)
    with pytest.raises(remote.RemoteError, match="No space left"):
        trees.upload_tree(storage, prefix, src, ["a", "b"], signer=signer)
    monkeypatch.setattr(remote, "transfer", transfer)
    # no tree, its files left for xcraft prune: another command may be uploading the same ones, as their tree
    assert not trees.tree_exists(storage, prefix)
    trees.upload_tree(storage, prefix, src, ["a", "b"], signer=signer)
    assert trees.tree_complete(storage, prefix)


def should_copy_a_tree_as_it_was_read_when_its_source_changes_meanwhile(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main, dev = Project.find().config.remote["main"], Project.find().config.remote["dev"]
    signer = release_signer(Project.find())
    assert signer
    prefix = f"builds/copied/{secrets.token_hex(4)}"
    for name in ("old", "new"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "file").write_text(name)
    trees.upload_tree(main, prefix, tmp_path / "old", ["file"], signer=signer)
    transfer = remote.transfer

    def racing(storage: Remote, files: Mapping[str, str | Path | remote.Located]) -> None:
        # another generation pushed to the source once the files of the one read are copied
        transfer(storage, files)
        monkeypatch.setattr(remote, "transfer", transfer)
        trees.upload_tree(main, prefix, tmp_path / "new", ["file"], signer=signer)

    monkeypatch.setattr(remote, "transfer", racing)
    assert trees.copy_tree(main, dev, prefix, signer=signer.key)
    trees.forget()  # for a new command
    assert trees.tree_complete(dev, prefix, trusted=signer)
    assert trees.read_manifest(dev, prefix, trusted=signer) == {"file": sha256_of(tmp_path / "old/file")}


def _check_storage(root: Path, build_signer: tuple[str, Path]) -> Remote:
    """Configure a storage of its own, check, empty, trusting the key of the builds: not the shared bucket of the tests,
    whose trees some of them break on purpose; and return it.
    """
    garage("bucket", "create", bucket := f"xcraft-check-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    garage("bucket", "website", "--allow", bucket)
    with (root / "xcraft.toml").open("a") as config:
        config.write(
            f'\n[remote.check]\nurl = "http://{bucket}.web.garage.localhost:{WEB_PORT}"\n'
            f's3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "{bucket}"\nbuild_keys = ["{build_signer[0]}"]\n'
        )
    return Project.find().config.remote["check"]


def should_verify_a_storage_and_repair_it_from_the_caches(
    root: Path, tmp_path: Path, build_signer: tuple[str, Path]
) -> None:
    storage = _check_storage(root, build_signer)
    project = Project.find()
    signer = release_signer(project)
    assert signer
    # a tree, like a build, cached here under the same path, and a source archive
    tree = f".xcraft/builds/{signer.key}/{ARCH}/checked/{secrets.token_hex(4)}"
    cached = project.state / "cache" / tree.removeprefix(".xcraft/")
    cached.mkdir(parents=True)
    for name in ("a", "b"):
        (cached / name).write_text(name)
    trees.upload_tree(storage, tree, cached, ["a", "b"], signer=signer)
    archive = tmp_path / "archive.tar.gz"
    archive.write_text("archive")
    source = f".xcraft/sources/{sha256_of(archive)}/{archive.name}"
    remote.upload(storage, source, archive)
    assert xcraft("verify", "--remote", "check") == (0, "✓ no integrity problems found\n")
    for path in (tree, source, source.rsplit("/", 1)[0], ".xcraft/"):
        assert xcraft("verify", path, "--remote", "check") == (0, "✓ no integrity problems found\n")
    # inside a tree, or nowhere, there is nothing to check
    for path in (trees.read_tree(storage, tree)[0], ".xcraft/nothing"):
        code, output = xcraft("verify", path, "--remote", "check")
        assert code == 1, output
        assert f"nothing to check under {path}:" in " ".join(output.split())
    # what the storage lost, or altered
    root_of_tree = trees.read_tree(storage, tree)[0]
    remote.delete(storage, [f"{root_of_tree}/a"])
    (tmp_path / "other").write_text("altered")
    remote.upload(storage, f"{root_of_tree}/b", tmp_path / "other")
    remote.upload(storage, source, tmp_path / "other")
    code, output = xcraft("verify", "--remote", "check")
    assert code == 1, output
    assert f"✗ {source}: not of its SHA-256" in output
    assert f"✗ {tree}: a: missing, b: not of its SHA-256" in output
    assert "2 broken. Run with --fix to attempt repairs." in output
    # sent again from the caches, which have them, the archive too, as the source cache would
    cache = project.source_cache / sha256_of(archive)
    cache.mkdir(parents=True)
    shutil.copy2(archive, cache / archive.name)
    code, output = xcraft("verify", "--remote", "check", "--fix")
    assert code == 0, output
    assert f"↑ {tree}: uploaded a matching copy from the local cache" in output
    assert f"↑ {source}: uploaded a matching copy from the local cache" in output
    assert xcraft("verify", "--remote", "check")[0] == 0
    # removed when the caches have them not, for the next push to send them again
    remote.delete(storage, [f"{root_of_tree}/a"])
    shutil.rmtree(cached)
    code, output = xcraft("verify", "--remote", "check", "--fix")
    assert code == 0, output
    assert f"- {tree}: deleted so the next push can upload it again" in output
    assert not trees.tree_exists(storage, tree)
    assert remote.listing(storage, f"{tree}/") == []
    assert xcraft("verify", "--remote", "check")[0] == 0


def should_tell_the_missing_files_of_the_trees_updated_in_place(
    root: Path, tmp_path: Path, build_signer: tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # like the snapshots and the compiler caches, whose files are in the tree itself
    storage, signer = _check_storage(root, build_signer), release_signer(Project.find())
    (tmp_path / "file").write_text("file")
    snapshot, cache = "repos/9.0/checked/latest", f".xcraft/ccache/9.0/{ARCH}/checked"
    for tree in (snapshot, cache):
        for name in ("a", "b"):
            remote.upload(storage, f"{tree}/{name}", tmp_path / "file")
        digest = sha256_of(tmp_path / "file")
        trees.write_manifest(storage, tree, {"a": digest, "b": digest}, signer=signer)
        remote.delete(storage, [f"{tree}/a"])
    code, output = xcraft("verify", "--remote", "check")
    assert code == 1, output
    assert f"✗ {cache}: a: missing" in output
    assert snapshot not in output
    code, output = xcraft("verify", "--remote", "check", "--published")
    assert code == 1, output
    assert f"✗ {snapshot}: a: missing" in output
    # the damaged files of a latest snapshot deleted, for the next publication to write them again rather than copy
    # them, not those of a dated one, which nothing writes again
    dated = snapshot.replace("latest", "2026-01-01")
    (tmp_path / "damaged").write_text("damage")
    for tree in (snapshot, dated):
        remote.upload(storage, f"{tree}/b", tmp_path / "damaged")
    trees.write_manifest(storage, dated, {"b": digest}, signer=signer)
    code, output = xcraft("verify", "--remote", "check", "--published", "--fix")
    assert code == 1, output
    assert f"✗ {dated}: b: not of its SHA-256 {digest[:12]}" in output
    assert not remote.exists(storage, f"{snapshot}/b")
    assert remote.exists(storage, f"{dated}/b")
    # but not those a publication writes meanwhile, which replaces the manifest
    remote.upload(storage, f"{snapshot}/b", tmp_path / "damaged")
    (tmp_path / "new").write_text("new")
    lost = remote.lost

    def publishing(storage: Remote, path: str, digest: str, *, unreadable: bool = False) -> bool:
        remote.delete(storage, [f"{snapshot}/{trees.MANIFEST}"])
        remote.upload(storage, f"{snapshot}/b", tmp_path / "new")
        trees.write_manifest(storage, snapshot, {"b": sha256_of(tmp_path / "new")}, signer=signer)
        return lost(storage, path, digest, unreadable=unreadable)

    with monkeypatch.context() as patch:
        patch.setattr(remote, "lost", publishing)
        code, output = xcraft("verify", snapshot, "--remote", "check", "--published", "--fix")
    assert code == 1, output
    assert remote.exists(storage, f"{snapshot}/b")
    assert xcraft("verify", snapshot, "--remote", "check", "--published") == (0, "✓ no integrity problems found\n")
    # nor the metadata of the latest snapshot of a cumulative stage, the only ones of its older versions, to restore:
    # as the signed inputs of its publication say, whatever the checkout configures, or when it has none, or of other
    # files, of a previous publication, the next one interrupted before writing its own
    cumulative, names = "repos/9.0/cumulative/latest", (f"base/{ARCH}/a.rpm", f"base/{ARCH}/repodata/repomd.xml")
    files = dict.fromkeys(names, digest)
    for dated, listed, kept in ((None, {}, True), ("2026-01-01", files, True), ("", {}, True), ("", files, False)):
        if dated is not None:
            inputs = upload.SnapshotInputs(keys={}, files=listed, snapshot=dated or None)
            (tmp_path / upload.INPUTS).write_text(inputs.model_dump_json())
            trees.upload_tree(storage, upload.inputs_tree(cumulative), tmp_path, [upload.INPUTS], signer=signer)
        for name in names:
            remote.upload(storage, f"{cumulative}/{name}", tmp_path / "damaged")
        trees.write_manifest(storage, cumulative, files, signer=signer)
        code, output = xcraft("verify", cumulative, "--remote", "check", "--published", "--fix")
        assert code == (1 if kept else 0), output
        assert ("restore them by hand" in " ".join(output.split())) == kept
        assert not remote.exists(storage, f"{cumulative}/{names[0]}")
        assert remote.exists(storage, f"{cumulative}/{names[1]}") == kept


def should_trust_only_the_signed_metadata_of_the_copies_signed_again(
    root: Path, tmp_path: Path, build_signer: tuple[str, Path]
) -> None:
    storage, build = _check_storage(root, build_signer), Signer(*build_signer)
    (tmp_path / "key.asc").write_text(build.public_key())
    remote.upload(storage, f"{trees.KEYS}/{build.key}.asc", tmp_path / "key.asc")
    # of a trusted key, but without the signature of its repomd.xml, its metadata list a package of other contents,
    # not deleted for it
    name, signed, pkgid = "a.rpm", f"{upstream_signed.PREFIX}/{build.key}/{ARCH}", "0" * 64
    primary = f'<package><checksum type="sha256" pkgid="YES">{pkgid}</checksum><location href="{name}"/></package>'
    other = f'<package pkgid="{pkgid}"></package>'
    repodata.write(tmp_path, {name: (primary, other, other)})
    for f in (tmp_path / "repodata").iterdir():
        remote.upload(storage, f"{signed}/repodata/{f.name}", f)
    (tmp_path / name).write_text("other")
    remote.upload(storage, f"{signed}/{name}", tmp_path / name)
    code, output = xcraft("verify", "--remote", "check", "--fix")
    assert code == 0, output
    assert remote.exists(storage, f"{signed}/{name}")


def should_verify_with_the_keys_the_reads_of_the_storage_trust(
    root: Path, tmp_path: Path, build_signer: tuple[str, Path]
) -> None:
    project, release = Project.find(), _check_storage(root, build_signer)
    ci = release_signer(project)
    assert ci
    (tmp_path / "entry").write_text("entry")
    tree = f".xcraft/ccache/9.0/{ARCH}/{secrets.token_hex(4)}"
    # signed by the key of main in dev, which trusts none of its own
    trees.upload_tree(project.config.remote["dev"], tree, tmp_path, ["entry"], signer=ci)
    config = root / "xcraft.toml"
    config.write_text(
        re.sub(r"\n\[sign\]\nkey = .*\ngnupghome = .*\n", "\n", config.read_text()).replace(
            f'build_keys = ["{ci.key}"]', f'build_keys = ["{"0" * 40}"]'
        )
    )
    assert xcraft("verify", tree, "--remote", "dev") == (0, "✓ no integrity problems found\n")
    # but not where only the key of the releases is
    trees.upload_tree(release, tree, tmp_path, ["entry"], signer=ci)
    code, output = xcraft("verify", tree, "--remote", "check")
    assert code == 1, output
    assert f"✗ {tree}: manifest not signed by a trusted key" in output


def should_tell_the_trees_without_a_manifest(root: Path, tmp_path: Path, build_signer: tuple[str, Path]) -> None:
    project, storage = Project.find(), _check_storage(root, build_signer)
    signer = release_signer(project)
    assert signer
    (tmp_path / "a.rpm").write_text("a")
    build = build_path(project, "trivial", "0" * 64, signer.key)
    iso, snapshot = iso_path(project, "0" * 64), "repos/9.0/checked/2026-01-01"
    whole = build_path(project, "with-deps", "0" * 64, signer.key)
    for tree in (build, iso, snapshot, whole):
        trees.upload_tree(storage, tree, tmp_path, ["a.rpm"], signer=signer)
    inside = trees.read_tree(storage, build)[0]
    remote.delete(storage, [f"{tree}/{trees.MANIFEST}" for tree in (build, iso, snapshot)])
    # nor do copies of the upstream packages whose repomd.xml the storage lost, with packages it cannot check
    copy, signed = f"{upstream_copy.PREFIX}/{ARCH}", f"{upstream_signed.PREFIX}/{signer.key}/{ARCH}"
    for directory in (copy, signed):
        remote.upload(storage, f"{directory}/a.rpm", tmp_path / "a.rpm")
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=1, minutes=1)

    def told(under: list[str] | None = None, *, published: bool = False) -> list[str]:
        planned = verify.plan(project, storage, published=published, under=under, now=later)

        def shown(*_: object) -> contextlib.AbstractContextManager[Callable[[int], None]]:
            return contextlib.nullcontext(lambda _: None)

        return [f"{p.path}: {p.why.split(':')[0]}" for p in verify.remote_problems(storage, planned, shown)]

    assert told() == [
        f"{build}: it has no manifest",
        f"{iso}: it has no manifest",
        f"{signed}: repodata/repomd.xml is lost, so its packages can't be checked",
        f"{copy}: repodata/repomd.xml is lost, so its packages can't be checked",
    ]
    assert f"{snapshot}: it has no manifest" in told(published=True)
    assert told([build]) == [f"{build}: it has no manifest"]
    # a part of one is not one
    with pytest.raises(RuntimeError, match="nothing to check under"):
        told([inside])
    # nor is one just written broken: its upload may be running
    assert xcraft("verify", "--remote", "check", "--published") == (0, "✓ no integrity problems found\n")


def should_repair_a_compiler_cache_without_removing_its_other_entries(
    root: Path, tmp_path: Path, build_signer: tuple[str, Path]
) -> None:
    storage, signer = _check_storage(root, build_signer), release_signer(Project.find())
    tree, cache = f".xcraft/ccache/9.0/{ARCH}/trivial", root / ".xcraft/ccache/trivial"
    (cache / "0").mkdir(parents=True)
    names = ["0/healthy", "0/here", "0/lost", "0/altered"]
    for name in names:
        (cache / name).write_text(name)
        remote.upload(storage, f"{tree}/{name}", cache / name)
    trees.write_manifest(storage, tree, {n: sha256_of(cache / n) for n in names}, signer=signer)
    (tmp_path / "other").write_text("other")
    remote.delete(storage, [f"{tree}/0/here", f"{tree}/0/lost"])
    remote.upload(storage, f"{tree}/0/altered", tmp_path / "other")
    for name in ("0/healthy", "0/lost", "0/altered"):  # on another machine only
        (cache / name).unlink()
    code, output = xcraft("verify", "--remote", "check", "--fix")
    assert code == 1, output
    assert "run xcraft push upstream or xcraft push ccache" in " ".join(output.split())
    assert sorted(remote.listing(storage, f"{tree}/")) == ["0/healthy", "0/here", trees.MANIFEST]
    # all of them here
    for name in names:
        (cache / name).write_text(name)
    code, output = xcraft("verify", "--remote", "check", "--fix")
    assert code == 0, output
    assert f"↑ {tree}: uploaded a matching copy from the local cache" in output
    assert xcraft("verify", "--remote", "check") == (0, "✓ no integrity problems found\n")


def should_not_remove_what_could_only_not_be_read(
    root: Path, tmp_path: Path, build_signer: tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = _check_storage(root, build_signer)
    (archive := tmp_path / "archive.tar.gz").write_text("archive")
    source = f".xcraft/sources/{sha256_of(archive)}/{archive.name}"
    remote.upload(storage, source, archive)
    # another public URL than the storage listed, or none answering
    config = root / "xcraft.toml"
    for url, why in (("http://localhost:1", "unreadable"), (f"{storage.url}/elsewhere", "missing")):
        text = config.read_text()
        config.write_text(text.replace(f'url = "{storage.url}"', f'url = "{url}"'))
        code, output = xcraft("verify", "--remote", "check", "--fix")
        assert code == 1, output
        assert f"✗ {source}: {why}" in output
        assert "1 not repaired" in output
        config.write_text(text)
    assert xcraft("verify", "--remote", "check") == (0, "✓ no integrity problems found\n")
    # nor is a latest snapshot repaired when one of its damaged files only is deleted, the storage failing to give the
    # other, like with a node down
    signer = release_signer(Project.find())
    assert signer
    snapshot, names = "repos/9.0/checked/latest", ("deleted", "failing")
    for name in names:
        remote.upload(storage, f"{snapshot}/{name}", archive)
    trees.write_manifest(storage, snapshot, dict.fromkeys(names, sha256_of(archive)), signer=signer)
    (tmp_path / "damaged").write_text("damaged")
    for name in names:
        remote.upload(storage, f"{snapshot}/{name}", tmp_path / "damaged")
    lost = remote.lost

    def failing(storage: Remote, path: str, digest: str, *, unreadable: bool = False) -> bool:
        if path.endswith("/failing"):
            msg = f"the storage lists {path} but fails to return it"
            raise remote.RemoteError(msg)
        return lost(storage, path, digest, unreadable=unreadable)

    with monkeypatch.context() as patch:
        patch.setattr(remote, "lost", failing)
        code, output = xcraft("verify", snapshot, "--remote", "check", "--published", "--fix")
    assert code == 1, output
    assert "1 not repaired" in output
    assert not remote.exists(storage, f"{snapshot}/deleted")
    assert remote.exists(storage, f"{snapshot}/failing")
    # nor when S3 does not answer either
    unreachable = storage.model_copy(update={"s3_endpoint": "http://localhost:1"})
    with pytest.raises(remote.RemoteError):
        remote.lost(unreachable, source, sha256_of(archive))


def _image() -> tuple[str, dict[str, bytes]]:
    """Return the digest of the index of a new image, of a layer of one file, for the platform of the tests and
    another one, and its blobs, by digest, as a registry serves them.
    """
    blobs: dict[str, bytes] = {}

    def blob(data: bytes) -> dict[str, object]:
        blobs[digest := f"sha256:{hashlib.sha256(data).hexdigest()}"] = data
        return {"digest": digest, "size": len(data)}

    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        info = tarfile.TarInfo("unique")
        info.size = len(content := secrets.token_hex(16).encode())
        tar.addfile(info, io.BytesIO(content))
    manifests = []
    for platform in (PLATFORM, "linux/s390x"):
        os_, architecture, *variant = platform.split("/")
        config = {"architecture": architecture, "os": os_, **({"variant": variant[0]} if variant else {})}
        rootfs = {"type": "layers", "diff_ids": [f"sha256:{hashlib.sha256(layer.getvalue()).hexdigest()}"]}
        manifest = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                **blob(json.dumps({**config, "rootfs": rootfs}).encode()),
            },
            "layers": [
                {"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", **blob(gzip.compress(layer.getvalue()))}
            ],
        }
        manifests.append(
            {"mediaType": manifest["mediaType"], **blob(json.dumps(manifest).encode()), "platform": config}
        )
    index = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": manifests}
    return str(blob(json.dumps(index).encode())["digest"]), blobs


def should_pull_the_base_image_from_the_storage_once_its_registry_dropped_it(root: Path, tmp_path: Path) -> None:
    """The base image is copied to the storage as its registry serves it, the blobs of the platform only, once,
    checked by xcraft verify, and pulled from there when the registry cannot give it, but not a copy of other contents.
    """
    pinned, blobs = _image()

    class Registry(http.server.BaseHTTPRequestHandler):
        """A registry of the image, giving it with an anonymous token only, like ghcr.io."""

        def do_GET(self) -> None:
            body = b'{"token": "anonymous"}' if self.path.startswith("/token?") else b""
            if not body and self.headers.get("Authorization") != "Bearer anonymous":
                self.send_response(http.HTTPStatus.UNAUTHORIZED)
                realm = f"http://localhost:{server.server_port}/token"
                self.send_header("WWW-Authenticate", f'Bearer realm="{realm}",service="test",scope="pull"')
            else:
                body = body or blobs.get(self.path.rsplit("/", 1)[-1], b"")
                self.send_response(http.HTTPStatus.OK if body else http.HTTPStatus.NOT_FOUND)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002, as http.server names it
            pass

    config = root / "xcraft.toml"
    storage = Project.find().config.remote["dev"]
    with http.server.ThreadingHTTPServer(("localhost", 0), Registry) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            ref = f"localhost:{server.server_port}/test/base:1@{pinned}"
            text = re.sub(r"^base_image = .*$", f'base_image = "{ref}"', config.read_text(), flags=re.MULTILINE)
            config.write_text(text)
            code, output = xcraft("push", "image", "--to", "dev")
            assert code == 0, output
            assert f"↑ the base image of {ARCH}" in output
            # of the platform of the tests only
            index = json.loads(blobs[pinned])
            manifest = json.loads(blobs[index["manifests"][0]["digest"]])
            copied = [
                pinned,
                index["manifests"][0]["digest"],
                manifest["config"]["digest"],
                manifest["layers"][0]["digest"],
            ]
            assert sorted(remote.listing(storage, f"{image_copy.PREFIX}/")) == sorted(d[7:] for d in copied)
            assert xcraft("push", "image", "--to", "dev") == (
                0,
                f"the base image of {ARCH} is in the remote storage already\n",
            )
            # a blob the storage altered is found by xcraft verify, which deletes it, for the next push to copy it
            layer = f"{image_copy.PREFIX}/{manifest['layers'][0]['digest'][7:]}"
            (tmp_path / "other").write_bytes(gzip.compress(b"other"))
            remote.upload(storage, layer, tmp_path / "other")
            code, output = xcraft("verify", image_copy.PREFIX, "--remote", "dev", "--fix")
            assert f"not of its SHA-256 {manifest['layers'][0]['digest'][7:19]}" in output, output
            assert not remote.exists(storage, layer)
            assert xcraft("push", "image", "--to", "dev") == (0, f"↑ the base image of {ARCH}\n")
            assert xcraft("verify", image_copy.PREFIX, "--remote", "dev") == (0, "✓ no integrity problems found\n")
        finally:
            server.shutdown()
    try:
        image = container.base_image(project := Project.find())
        assert image == manifest["config"]["digest"][7:]
        # a copy of other contents is refused
        subprocess.run(["podman", "rmi", "-f", image], check=True, capture_output=True)
        shutil.rmtree(project.state / "cache/base")
        remote.upload(storage, layer, tmp_path / "other")
        with pytest.raises(image_copy.ImageError, match="has contents of another digest"):
            container.base_image(Project.find())
    finally:
        subprocess.run(["podman", "rmi", "-f", manifest["config"]["digest"][7:]], check=False, capture_output=True)
        remote.delete(storage, [f"{image_copy.PREFIX}/{d[7:]}" for d in copied])


def should_read_only_the_byte_ranges_asked(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = Project.find().config.remote["main"]
    (tmp_path / "file").write_bytes(b"0123456789")
    remote.upload(storage, "ranges/file", tmp_path / "file")
    # publicly, or through S3: all the bytes asked, or none
    for read in (storage, storage.model_copy(update={"private": True, "url": "http://127.0.0.1:1"})):
        assert remote.byte_range(read, "ranges/file", 2, 5) == b"234"
        assert remote.byte_range(read, "ranges/file", 8, 12) is None
        assert remote.byte_range(read, "ranges/file", 20, 30) is None
        assert remote.byte_range(read, "ranges/missing", 0, 1) is None

    class Answering(http.server.BaseHTTPRequestHandler):
        """A storage answering a range with the whole file, another range, a part of the range, or breaking the
        connection in the middle of it. It answers as a proxy too, whose requests have whole URLs.
        """

        def do_GET(self) -> None:
            status, answered, body = {
                "/whole": (200, None, b"0123456789"),
                "/other": (206, "bytes 0-2/10", b"012"),
                "/short": (206, "bytes 2-4/10", b"23"),
                "/cut": (206, "bytes 2-4/10", b"23"),
                "http://storage.invalid/range": (206, "bytes 2-4/10", b"234"),
            }[self.path]
            self.send_response(status)
            if answered:
                self.send_header("Content-Range", answered)
            self.send_header("Content-Length", str(len(body) + (self.path == "/cut")))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002, as http.server names it
            pass

    with http.server.ThreadingHTTPServer(("localhost", 0), Answering) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            answering = storage.model_copy(update={"url": f"http://localhost:{server.server_port}"})
            for path in ("whole", "other", "short"):
                assert remote.byte_range(answering, path, 2, 5) is None, path
            with pytest.raises(remote.RemoteError, match="/cut: "):
                remote.byte_range(answering, "cut", 2, 5)
            monkeypatch.delenv("no_proxy", raising=False)
            monkeypatch.delenv("NO_PROXY", raising=False)
            monkeypatch.setenv("http_proxy", answering.url)
            monkeypatch.setattr(urllib.request, "_opener", None)  # which has the proxies of its first use
            proxied = storage.model_copy(update={"url": "http://storage.invalid"})
            assert remote.byte_range(proxied, "range", 2, 5) == b"234"
        finally:
            server.shutdown()


def should_take_what_a_storage_fails_to_give_for_lost_only_when_asked(root: Path) -> None:
    class Failing(http.server.BaseHTTPRequestHandler):
        """A storage having its files, but failing in the middle of them, like when it lost a block, or a node."""

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()

        def do_GET(self) -> None:
            self.do_HEAD()
            self.wfile.write(b"the start")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002, as http.server names it
            pass

    with http.server.ThreadingHTTPServer(("localhost", 0), Failing) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        storage = Project.find().config.remote["main"]
        storage = storage.model_copy(update={"s3_endpoint": f"http://localhost:{server.server_port}"})
        try:
            with pytest.raises(remote.RemoteError, match=r"fails to return it\. It is lost"):
                remote.lost(storage, "file", "a" * 64)
            assert remote.lost(storage, "file", "a" * 64, unreadable=True)
        finally:
            server.shutdown()
    for args in (["--fix"], ["--remote", "main"]):  # without the storage, or the repair
        code, output = xcraft("verify", "--delete-unreadable", *args)
        assert code == 2, output


def should_verify_the_caches_and_remove_what_fails(root: Path) -> None:
    project = Project.find()
    good = project.source_cache / hashlib.sha256(b"good").hexdigest() / "good.tar.gz"
    bad = project.source_cache / ("0" * 64) / "bad.tar.gz"
    for path, text in ((good, "good"), (bad, "bad")):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    iso = project.state / "cache/isos" / ARCH / ("1" * 64)
    iso.mkdir(parents=True)
    (iso / "image.iso").write_text("image")
    (iso / "image.json").write_text('{"sha256": "' + "2" * 64 + '"}')
    # truncated, like when the disk filled up
    truncated = iso.with_name("3" * 64)
    shutil.copytree(iso, truncated)
    (truncated / "image.json").write_text('{"sha')
    # or without its image
    lost = iso.with_name("4" * 64)
    shutil.copytree(iso, lost)
    (lost / "image.iso").unlink()
    # a build of its signed manifest, and one cached by an older xcraft, without
    signer = release_signer(project)
    assert signer
    built = signed_build_dir(project, signer.key, "toy", "5" * 64)
    (built / "SRPMS").mkdir(parents=True)
    (built / "SRPMS/toy").write_text("toy")  # not an RPM, which rpm -K checks
    (built / KEY_FILE).write_text(signer.public_key())
    write_build_manifest(project, "toy", "5" * 64, built, signer)
    shutil.copytree(built, older := built.with_name("6" * 64))
    (older / trees.MANIFEST).unlink()
    # or with a damaged key, not text
    shutil.copytree(built, damaged := built.with_name("7" * 64))
    (damaged / KEY_FILE).write_bytes(b"\xff\xfe")
    # or an unreadable manifest
    shutil.copytree(built, unreadable := built.with_name("8" * 64))
    (unreadable / trees.MANIFEST).chmod(0)
    code, output = xcraft("verify")
    assert code == 1, output
    for broken in (older, damaged, unreadable):
        assert f"✗ {broken}: the cached build of toy has no valid manifest" in output
    assert str(built) not in output
    assert f"✗ {bad}: not of the SHA-256 it is named by" in output
    for broken in (iso, truncated):
        assert f"✗ {broken}: image.iso not of the SHA-256 of its image.json" in output
    assert f"✗ {lost}: no image.iso" in output
    assert str(good) not in output
    code, output = xcraft("verify", "--fix")
    assert code == 0, output
    assert not bad.parent.exists()
    assert not iso.exists()
    assert not truncated.exists()
    assert not lost.exists()
    assert not older.exists()
    assert not damaged.exists()
    assert not unreadable.exists()
    assert good.exists()
    assert built.exists()
    assert xcraft("verify")[0] == 0
    # which are not what is published
    code, output = xcraft("verify", "--published")
    assert code == 2, output
    assert "--published requires --remote" in output


def should_trust_only_trees_signed_by_a_build_key(root: Path, tmp_path: Path) -> None:
    storage = Project.find().config.remote.get("main")
    assert storage
    src = tmp_path / "tree"
    src.mkdir()
    (src / "file").write_text("trusted")
    prefix = f"builds/security/{secrets.token_hex(4)}"
    signer = release_signer(Project.find())
    assert signer
    # Verification keys neither select the signer nor need to be configured for uploads.
    trees.upload_tree(storage.model_copy(update={"trusted_keys": []}), prefix, src, ["file"], signer=signer)
    assert trees.download_tree(storage, prefix, tmp_path / "valid")
    assert (tmp_path / "valid/file").read_text() == "trusted"
    assert trees.tree_exists(storage.model_copy(update={"trusted_keys": ["0" * 40, *storage.trusted_keys]}), prefix)
    assert not trees.tree_exists(storage.model_copy(update={"trusted_keys": []}), prefix)
    key = tmp_path / "key.asc"
    key.write_text(signer.public_key())
    remote.upload(storage, f"{trees.KEYS}/{'0' * 40}.asc", key)
    assert not trees.tree_exists(storage.model_copy(update={"trusted_keys": ["0" * 40]}), prefix)
    # A signed manifest cannot be transplanted to another build key.
    generation = trees.read_tree(storage, prefix)[0]
    remote.transfer(
        storage,
        {
            f"{prefix}-other/{trees.MANIFEST}": f"{prefix}/{trees.MANIFEST}",
            f"{prefix}-other/{generation.rsplit('/')[-1]}/file": f"{generation}/file",
        },
    )
    assert not trees.download_tree(storage, f"{prefix}-other", tmp_path / "wrong-path")
    # Changed bytes fail even when the manifest is authentic.
    (src / "file").write_text("tampered")
    remote.upload(storage, f"{generation}/file", src / "file")
    with pytest.raises(remote.RemoteError, match="corrupted"):
        trees.download_tree(storage, prefix, tmp_path / "corrupt")
    assert not (tmp_path / "corrupt").exists()
    # The manifest is signed in clear: the path of the files of the tree, then its files, with their sizes.
    signed = urllib.request.urlopen(f"{storage.url}/{prefix}/{trees.MANIFEST}").read().decode()  # noqa: S310, the test garage
    valid = tmp_path / "valid/file"
    text = f"{generation}\n{sha256_of(valid)} {valid.stat().st_size} file\n"
    assert signed.startswith("-----BEGIN PGP SIGNED MESSAGE-----\nHash: ")
    assert text in signed
    # Only its signed part is read: lines around it do not add files.
    tampered = f"{sha256_of(src / 'file')}  file"
    (src / trees.MANIFEST).write_text(f"{signed}{tampered}\n")
    remote.upload(storage, f"{prefix}/{trees.MANIFEST}", src / trees.MANIFEST)
    assert trees.read_manifest(storage, prefix) == {"file": sha256_of(tmp_path / "valid/file")}
    # Replacing both bytes and manifest still cannot forge the signature, nor remove it.
    for forged in (signed.replace(text, f"{generation}\n{tampered}\n"), f"{generation}\n{tampered}\n"):
        (src / trees.MANIFEST).write_text(forged)
        remote.upload(storage, f"{prefix}/{trees.MANIFEST}", src / trees.MANIFEST)
        assert not trees.tree_exists(storage, prefix)
    # nor is a signed one with a size that is not a number
    (src / "malformed").write_text(f"{generation}\n{sha256_of(valid)} x file\n")
    signer.clearsign(src / "malformed", src / trees.MANIFEST)
    remote.upload(storage, f"{prefix}/{trees.MANIFEST}", src / trees.MANIFEST)
    trees.forget()
    assert not trees.tree_exists(storage, prefix)


def should_update_a_tree_when_some_of_its_files_fail_to_download(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = Project.find().config.remote["main"]
    for name in ("good", "failing"):
        (tmp_path / name).write_text(name)
    prefix = f"trees/{secrets.token_hex(4)}"
    trees.upload_tree(storage, prefix, tmp_path, ["good", "failing"], signer=release_signer(Project.find()))
    download = remote.download

    def failing(storage: Remote, path: str, dest: Path, **kwargs: Callable[..., None]) -> bool:
        if path.endswith("/failing"):
            raise remote.RemoteError(path)  # transient, which no storage can do on purpose
        return download(storage, path, dest, **kwargs)

    monkeypatch.setattr(remote, "download", failing)
    assert trees.update_tree(Project.find(), prefix, root / "dest", lambda *_: True) == 1
    assert [p.name for p in (root / "dest").iterdir()] == ["good"]


def should_fetch_trees_from_dev_when_the_main_copy_is_untrusted_or_corrupted(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    project = Project.find()
    main, dev = project.config.remote["main"], project.config.remote["dev"]
    signer = release_signer(project)
    assert signer
    src = tmp_path / "src"
    src.mkdir()
    (src / "file").write_text("trusted payload")
    prefix = f"builds/security/{secrets.token_hex(4)}"
    manifest = trees.upload_tree(dev, prefix, src, ["file"], signer=signer)
    # Main has an unsigned tree. Only its metadata may be downloaded before trying dev.
    remote.upload(main, f"{prefix}/file", src / "file")
    (src / trees.MANIFEST).write_text(trees.manifest_text(prefix, manifest))
    remote.upload(main, f"{prefix}/{trees.MANIFEST}", src / trees.MANIFEST)
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        assert trees.tree_available(project, prefix)
        assert trees.fetch_tree(project, prefix, tmp_path / "valid")
    assert (tmp_path / "valid/file").read_text() == "trusted payload"
    assert not any(f"downloading {main.url}/{prefix}/file " in line for line in caplog.messages)
    generation = trees.generation(prefix, manifest)
    assert any(f"downloading {dev.url}/{generation}/file " in line for line in caplog.messages)
    # The bucket does not grant trust. An unknown signer must not trigger payload downloads in either bucket.
    project.config.remote["main"] = main.model_copy(update={"trusted_keys": ["0" * 40]})
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        assert not trees.tree_available(project, prefix)
        assert not trees.fetch_tree(project, prefix, tmp_path / "untrusted")
    assert not any(f"/{prefix}/file " in line for line in caplog.messages)
    assert not (tmp_path / "untrusted").exists()
    # A signed but corrupt main payload can fall back to a valid dev copy too.
    project.config.remote["main"] = main
    trees.upload_tree(main, prefix, src, ["file"], signer=signer)
    (src / "file").write_text("corrupted main payload")
    remote.upload(main, f"{prefix}/file", src / "file")
    assert trees.fetch_tree(project, prefix, tmp_path / "fallback")
    assert (tmp_path / "fallback/file").read_text() == "trusted payload"


def should_push_to_main_only_the_developer_source_archives_of_their_manifest(root: Path, tmp_path: Path) -> None:
    storage = Project.find().config.remote.get("main")
    assert storage
    dev_storage = Project.find().config.remote["dev"]
    archive = tmp_path / f"source-{secrets.token_hex(4)}"
    archive.write_text("source archive")
    digest = sha256_of(archive)
    path = source_path(archive.name, digest)
    write_manifest(root / "base/trivial/sources", {archive.name: digest})
    remote.upload(dev_storage, path, archive)  # by a developer
    code, output = xcraft("push", "--to", "main")
    assert code == 1
    assert "not in the source cache" in output
    assert xcraft("fetch", "sources")[0] == 0
    code, output = xcraft("push", "--to", "main")
    assert code == 1, output
    assert f"↑ {archive.name}" in output
    assert remote.download(storage, path, tmp_path / "uploaded")
    assert sha256_of(tmp_path / "uploaded") == digest
    archive.write_text("corrupted developer archive")
    remote.upload(dev_storage, path, archive)
    shutil.rmtree(Project.find().source_cache)
    assert xcraft("push", "--to", "main")[0] == 1  # a changed developer copy cannot replace an existing main copy
    assert remote.download(storage, path, tmp_path / "still-trusted")
    assert sha256_of(tmp_path / "still-trusted") == digest
    remote.delete(storage, [path])
    code, output = xcraft("push", "--to", "main")
    assert code == 1
    assert "not in the source cache" in output
    code, output = xcraft("fetch", "sources")
    assert code == 1
    assert "does not match the SHA-256 of the manifest" in output
    assert not remote.exists(storage, path)


def should_push_only_the_source_archives_of_the_packages_of_the_architecture(root: Path) -> None:
    # one of another architecture, whose archives that one fetches and pushes: not here
    other = "aarch64" if ARCH == "x86_64_v2" else "x86_64"
    write_spec(root, "elsewhere")
    spec = root / "base/elsewhere/elsewhere.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch\n", f"ExclusiveArch: {other}\n") + "%changelog\n")
    write_manifest(root / "base/elsewhere/sources", {"elsewhere-1.0.tar.gz": "0" * 64})
    code, output = xcraft("push", "--to", "main")
    assert code == 1, output  # not built
    assert "elsewhere-1.0.tar.gz" not in output, output


def _dev_only(root: Path) -> tuple[str, Signer]:
    """Configure the project with the dev bucket only, and return that configuration, and the developer's key made."""
    config = re.sub(r"\[remote.main\]\n.*?(?=\[remote.dev\])", "", unsigned(REMOTE), flags=re.DOTALL)
    (root / "xcraft.toml").write_text(config)
    return config, create_dev_key(Project.find(), "Developer")


def should_push_and_fetch_sources_with_the_dev_bucket_only(root: Path, tmp_path: Path) -> None:
    _dev_only(root)
    archive = tmp_path / f"source-{secrets.token_hex(4)}"
    archive.write_text("developer source")
    digest = cache_source(Project.find().source_cache, archive)
    write_manifest(root / "base/trivial/sources", {archive.name: digest})
    assert xcraft("push", "sources")[0] == 0
    shutil.rmtree(Project.find().source_cache)
    assert xcraft("fetch")[0] == 0  # a developer-only configuration can fetch sources without a main bucket
    assert (Project.find().source_cache / digest / archive.name).read_text() == archive.read_text()


def should_push_and_fetch_builds_with_the_dev_bucket_only(root: Path) -> None:
    _, signer = _dev_only(root)
    assert xcraft("build", "trivial", "--fetch=none")[0] == 0
    assert xcraft("push", "builds", "trivial")[0] == 0
    storage = Project.find().config.remote["dev"]
    paths = remote.listing(storage, f".xcraft/builds/{signer.key}/{ARCH}/trivial/")
    assert any(path.endswith(trees.MANIFEST) for path in paths)
    assert not any(path.endswith(".asc") for path in paths if not path.endswith(trees.MANIFEST))
    assert signer.key not in storage.trusted_keys
    shutil.rmtree(root / ".xcraft/cache/builds")
    code, output = xcraft("fetch", "builds", "trivial")
    assert code == 0, output
    assert "1 fetched" in output


def should_fetch_compiler_caches_from_dev_when_main_is_unreachable(root: Path) -> None:
    config, _ = _dev_only(root)
    (root / "xcraft.toml").write_text(config + '\n[remote.main]\nurl = "http://localhost:1"\n')
    cache = root / ".xcraft/ccache/trivial"
    (cache / "0").mkdir(parents=True, exist_ok=True)  # like those of ccache
    (cache / "0/entry").write_text("cached object")
    assert xcraft("push", "ccache", "trivial")[0] == 0
    shutil.rmtree(cache)
    code, output = xcraft("fetch", "ccache", "trivial")
    assert code == 0, output
    assert (cache / "0/entry").read_text() == "cached object"


def should_push_again_the_compiler_cache_entries_the_storage_lost(root: Path) -> None:
    storage, cache = Project.find().config.remote["main"], root / ".xcraft/ccache/with-deps"
    (cache / "0").mkdir(parents=True, exist_ok=True)
    for name in ("kept", "lost"):
        (cache / "0" / name).write_text(name)
    assert xcraft("push", "ccache", "with-deps", "--to", "main")[0] == 0
    remote.delete(storage, [f".xcraft/ccache/9.0/{ARCH}/with-deps/0/lost"])
    shutil.copytree(cache, kept := root / "kept")
    shutil.rmtree(cache)
    code, output = xcraft("fetch", "ccache", "with-deps")
    assert code == 0, output
    assert "1 entries of the ccache of with-deps could not be downloaded" in output
    assert not (cache / "0/lost").exists()
    shutil.copytree(kept, cache, dirs_exist_ok=True)
    assert xcraft("push", "ccache", "with-deps", "--to", "main")[0] == 0
    shutil.rmtree(cache)
    assert xcraft("fetch", "ccache", "with-deps") == (0, "↓ with-deps\n1 fetched\n")
    assert (cache / "0/lost").read_text() == "lost"


def should_keep_the_compiler_caches_of_a_preview_beside_the_release_ones(root: Path) -> None:
    storage, name = Project.find().config.remote["main"], f"p{secrets.token_hex(4)}"  # not shared with other tests
    write_spec(root, name)
    cache = root / f".xcraft/ccache/{name}"
    (cache / "0").mkdir(parents=True)
    (cache / "0/released").write_text("released")
    (cache / "0/shared").write_text("released")  # like the manifest of a source, listing its results
    commit_base(root, fetched=True)
    assert xcraft("push", "ccache", name, "--to", "main")[0] == 0
    # the preview's, which leaves the release's as it is
    git(root, "checkout", "-qb", "preview/qcow2")
    config = root / "xcraft.toml"
    config.write_text(f'preview = "qcow2"\n{config.read_text()}')
    (cache / "0/released").unlink()
    (cache / "0/previewed").write_text("previewed")
    (cache / "0/shared").write_text("previewed")
    assert xcraft("push", "ccache", name, "--to", "main")[0] == 0
    released, previewed = (f".xcraft/ccache/9.0/{line}{ARCH}/{name}/" for line in ("", "qcow2/"))
    assert sorted(remote.listing(storage, released)) == ["0/released", "0/shared", trees.MANIFEST]
    assert sorted(remote.listing(storage, previewed)) == ["0/previewed", "0/shared", trees.MANIFEST]
    # fetched with the entries of the release's it does not have, of the code the release changed since
    shutil.rmtree(cache)
    assert xcraft("fetch", "ccache", name)[0] == 0
    assert sorted(p.name for p in (cache / "0").iterdir()) == ["previewed", "released", "shared"]
    assert (cache / "0/shared").read_text() == "previewed"


def should_refuse_to_push_without_the_dev_bucket(root: Path) -> None:
    (root / "xcraft.toml").write_text(
        re.sub(r"\[remote.dev\]\n.*?(?=\[publish\])", "", _dev_only(root)[0], flags=re.DOTALL)
    )
    code, output = xcraft("push", "sources")
    assert code == 2
    assert "remote.dev" in output


def should_download_a_file_beside_one_named_like_its_part(root: Path, tmp_path: Path) -> None:
    (root / "xcraft.toml").write_text(REMOTE)
    storage = Project.find().config.remote["main"]
    tree = f"trees/{secrets.token_hex(8)}"
    for name in ("file", "file.part"):
        (tmp_path / name).write_text(name)
        remote.upload(storage, f"{tree}/{name}", tmp_path / name)
    for name in ("file.part", "file"):
        assert remote.download(storage, f"{tree}/{name}", tmp_path / "tree" / name)
    assert {p.name: p.read_text() for p in (tmp_path / "tree").iterdir()} == {"file": "file", "file.part": "file.part"}


def should_read_the_files_whose_names_urls_encode(root: Path, tmp_path: Path) -> None:
    (root / "xcraft.toml").write_text(REMOTE)
    storage = Project.find().config.remote["main"]
    (tmp_path / "file").write_text("contents")
    path = f".xcraft/sources/{secrets.token_hex(32)}/a#b?c%41 d+e~f^g é.tar.gz"
    assert not remote.exists(storage, path)
    remote.upload(storage, path, tmp_path / "file")
    assert remote.exists(storage, path)
    assert remote.modified(storage, path)
    assert remote.download(storage, path, tmp_path / "downloaded")
    assert (tmp_path / "downloaded").read_text() == "contents"


def should_keep_embargoed_builds_in_the_private_storage(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_signer: tuple[str, Path]
) -> None:
    garage("bucket", "create", bucket := f"xcraft-private-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    private = f'[remote.private]\ns3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "{bucket}"\n'
    config = unsigned(REMOTE)
    (root / "xcraft.toml").write_text(f'{config}{private}trusted_keys = ["{build_signer[0]}"]\n')
    (root / ".gitignore").write_text(".xcraft/\n")
    archive = tmp_path / f"trivial-{secrets.token_hex(4)}.tar.gz"
    archive.write_text(archive.name)
    cache_source(Project.find().source_cache, archive)
    write_manifest(root / "base/trivial/sources", {archive.name: sha256_of(archive)})
    commit_base(root, fetched=True)
    monkeypatch.setenv("GNUPGHOME", str(build_signer[1]))
    # not used off the embargo branches
    assert [s.bucket for s in remote.storages(Project.find())] == ["xcraft", "xcraft-dev"]
    assert xcraft("push", "sources", "--to", "auto")[0] == 0
    assert xcraft("push", "sources", "--check")[0] == 0
    assert xcraft("push", "sources", "--check", "--to", "private")[0] == 1
    assert xcraft("branch", "embargo", "xsa-123", "--at", "master")[0] == 0
    git(root, "checkout", "-q", "embargo/xsa-123")
    trees.forget()  # for a new command
    assert [s.bucket for s in remote.storages(Project.find())] == ["xcraft", "xcraft-dev", bucket]
    assert xcraft("push", "sources", "--to", "auto")[0] == 0
    assert xcraft("push", "sources", "--check", "--to", "private")[0] == 0
    assert xcraft("build", "trivial")[0] == 0
    # nothing goes to the public buckets
    code, output = xcraft("push", "builds", "trivial", "--key", build_signer[0], "--to", "main")
    assert code == 2
    # in the box of the error, wrapped
    assert "on an embargo branch, nothing goes to the main remote storage" in " ".join(
        re.sub("[│╭╮╰╯─]", " ", output).split()
    )
    code, output = xcraft("push", "builds", "trivial", "--key", build_signer[0], "--to", "private")
    assert code == 0, output
    # nor copied from the private one, but to main, for the release
    code, output = xcraft("push", "--from", "private")
    assert code == 2
    assert "on an embargo branch, nothing goes to the dev remote storage" in " ".join(
        re.sub("[│╭╮╰╯─]", " ", output).split()
    )
    # not read off the branch
    entry = root / ".xcraft/ccache/trivial/0" / secrets.token_hex(4)
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("cached object")
    code, output = xcraft("push", "ccache", "trivial", "--key", build_signer[0], "--to", "private")
    assert code == 0, output
    entry.unlink()
    git(root, "checkout", "-q", "master")
    assert xcraft("fetch", "ccache", "trivial")[0] == 0
    assert not entry.exists()
    git(root, "checkout", "-q", "embargo/xsa-123")
    assert xcraft("fetch", "ccache", "trivial")[0] == 0
    assert entry.read_text() == "cached object"
    # fetched by another checkout of the branch, through S3
    other = tmp_path / "elsewhere" / "xcraft"
    shutil.copytree(root, other, ignore=shutil.ignore_patterns(".xcraft"))
    monkeypatch.setenv("XCRAFT_PROJECT", str(other))
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "↓ trivial fetched" in output.splitlines()
    # released: copied to the main bucket, server-side, as it is
    project = Project.find()
    path = build_path(project, "trivial", cache_keys(project)["trivial"], build_signer[0])
    assert not trees.tree_exists(project.config.remote["main"], path)
    assert xcraft("push", "--from", "private", "--to", "main", "builds")[0] == 2
    # but incomplete, without with-deps
    code, output = xcraft("push", "--from", "private", "--to", "main")
    assert code == 1, output
    assert output.splitlines()[-2] == "1 source archives and 1 builds copied"
    assert output.splitlines()[-1] == "in neither the private nor the main remote storage: with-deps"
    assert trees.tree_exists(project.config.remote["main"], path)
    # nor to a storage trusting no key, which no build can be copied to
    untrusting = project.config.remote["main"].model_copy(update={"trusted_keys": []})
    assert copy_packages(project, project.config.remote["private"], untrusting) == ["trivial", "with-deps"]
    code, output = xcraft("push", "builds", "with-deps", "--key", build_signer[0], "--to", "private")
    assert code == 0, output
    assert xcraft("push", "--from", "private", "--to", "main") == (
        0,
        "↑ with-deps\n0 source archives and 1 builds copied\n",
    )


def should_push_again_the_builds_the_storage_lost_files_of(root: Path) -> None:
    code, output = xcraft("build", "--final")
    assert code == 0, output
    project = Project.find()
    signer = release_signer(project)
    assert signer
    main, dev = project.config.remote["main"], project.config.remote["dev"]
    keys = cache_keys(project)
    tree = build_path(project, "trivial", keys["trivial"], signer.key)

    def lose(storage: Remote) -> str:
        trees.forget()  # for a new command
        directory, files = trees.read_tree(storage, tree, trusted=signer)
        lost = f"{directory}/{next(f for f in files if f.startswith('RPMS/'))}"
        remote.delete(storage, [lost])
        return lost

    for storage in ("main", "dev"):
        assert xcraft("push", "builds", "--final", "--to", storage)[0] == 0
    # from the cache
    lost = lose(main)
    assert xcraft("push", "builds", "--final", "--to", "main") == (
        0,
        "↑ trivial\n1 pushed, 1 already in the remote storage\n",
    )
    assert remote.exists(main, lost)
    # from another storage
    lost = lose(main)
    assert xcraft("push", "--from", "dev", "--to", "main") == (
        0,
        "↑ trivial\n0 source archives and 1 builds copied\n",
    )
    assert remote.exists(main, lost)
    # which lost it too: the others are copied
    lose(main)
    lose(dev)
    others = build_path(project, "with-deps", keys["with-deps"], signer.key)
    remote.delete(main, [f"{others}/{trees.MANIFEST}"])
    code, output = xcraft("push", "--from", "dev", "--to", "main")
    assert code == 1, output
    assert output.splitlines() == [
        "↑ with-deps",
        "0 source archives and 1 builds copied",
        "in neither the dev nor the main remote storage: trivial",
    ]
    # nor with a package damaged in the cache since it was signed, which the manifest would record
    lost = lose(main)
    directory = trees.read_tree(main, tree, trusted=signer)[0]
    cached = signed_build_dir(project, signer.key, "trivial", keys["trivial"]) / lost.removeprefix(f"{directory}/")
    with cached.open("ab") as damaged:
        damaged.write(b"damage")
    code, output = xcraft("push", "builds", "--final", "--to", "main")
    assert code == 1, output
    assert not remote.exists(main, lost)
    # nor without it, which the manifest of the cached build lists, the first time too
    cached.unlink()
    remote.delete(main, [f"{tree}/{trees.MANIFEST}"])
    code, output = xcraft("push", "builds", "--final", "--to", "main")
    assert code == 1, output
    assert f"not those of its manifest: {lost.removeprefix(f'{directory}/')}" in output
    assert not trees.tree_exists(main, tree, trusted=signer)


def _refusal(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Return why nothing goes to the main storage from `checkout`, if so."""
    monkeypatch.setenv("XCRAFT_PROJECT", str(checkout))
    try:
        remote.named_storage(Project.find(), "main")
    except remote.RemoteError as e:
        return str(e)
    return ""


def should_keep_from_the_public_storages_what_has_commits_under_embargo(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "xcraft.toml").write_text(REMOTE)
    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root)

    def refusal(checkout: Path = root) -> str:
        return _refusal(checkout, monkeypatch)

    def commit(name: str) -> None:
        (root / name).write_text(name)
        git(root, "add", name)
        git(root, "commit", "-qm", name)

    under = "on an embargo branch, nothing goes to the main remote storage. Use --to private."
    unknown = (
        "whether the checkout is under embargo is unknown, so nothing can go to the main remote storage: fetch master"
    )
    # nothing fetched from origin: the local branches tell nothing
    assert refusal()[: len(unknown)] == unknown
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    assert refusal() == ""
    assert xcraft("branch", "embargo", "xsa-123", "--at", "master")[0] == 0
    git(root, "checkout", "-q", "embargo/xsa-123")
    assert refusal() == under
    # a branch of it, without commits of its own yet, master having moved since, but not master
    git(root, "checkout", "-q", "master")
    commit("master")
    assert refusal() == ""
    git(root, "checkout", "-qb", "early", "embargo/xsa-123")
    commit("early")
    assert refusal() == under
    git(root, "checkout", "-q", "embargo/xsa-123")
    commit("fix")
    # a branch of it, master merged into it or it into another one, the merge in progress too
    git(root, "checkout", "-qb", "developer")
    commit("developer")
    assert refusal() == under
    git(root, "merge", "-q", "--no-edit", "master")
    assert refusal() == under
    git(root, "checkout", "-qb", "feature", "master")
    assert refusal() == ""
    git(root, "merge", "-q", "--no-commit", "--no-ff", "embargo/xsa-123")
    assert refusal() == under
    git(root, "merge", "--abort")
    # merged without its declaration, like by mistake: told by its commits
    git(root, "checkout", "-qb", "undeclared", "master")
    git(root, "merge", "-q", "--no-commit", "--no-ff", "embargo/xsa-123")
    config = root / "xcraft.toml"
    config.write_text(config.read_text().replace('embargo = "xsa-123"\n', ""))
    git(root, "commit", "-qam", "undeclared")
    assert refusal() == under
    # the embargo branch renamed, or tagged like a release: told by the commits declaring it
    git(root, "branch", "-m", "embargo/xsa-123", "renamed")
    git(root, "tag", "release/9.0/stable/1", "renamed")
    assert refusal() == under
    git(root, "tag", "-d", "release/9.0/stable/1")
    # its declaration removed, and merged with another branch in one merge in progress
    git(root, "checkout", "-qb", "second", "renamed")
    config.write_text(config.read_text().replace('embargo = "xsa-123"\n', ""))
    git(root, "commit", "-qam", "second")
    git(root, "checkout", "-qb", "first", "master")
    commit("first")
    git(root, "checkout", "-q", "--detach", "master")
    git(root, "merge", "-q", "--no-ff", "--no-commit", "first", "second")
    assert refusal() == under
    git(root, "merge", "--abort")
    # its declaration unreadable, like a blob missing from a partial clone: unknown
    git(root, "checkout", "-q", "second")
    blob = git(root, "rev-parse", "renamed:xcraft.toml")
    stored = root / git(root, "rev-parse", "--git-path", f"objects/{blob[:2]}/{blob[2:]}")
    stored.rename(missing := tmp_path / "blob")
    assert refusal()[: len(unknown)] == unknown
    missing.rename(stored)
    git(root, "checkout", "-q", "undeclared")
    git(root, "branch", "-m", "renamed", "embargo/xsa-123")
    # checkouts without master, or the history since: told by the declaration, or not
    git(root, "branch", "other", "undeclared")
    clones = [["-b", "developer"], ["-b", "other"], ["-b", "other", "--depth=1", "--no-single-branch"]]
    for i, options in enumerate(clones):
        git(root, "clone", "-q", "--single-branch", *options, f"file://{root}", str(tmp_path / f"{i}/xcraft"))
    assert refusal(tmp_path / "0/xcraft") == under
    assert [refusal(tmp_path / f"{i}/xcraft")[: len(unknown)] for i in (1, 2)] == [unknown] * 2
    assert remote.named_storage(Project.find(), "main", remove=True)  # nothing goes there
    # lifted: the branch declares the maintenance branch, but its commits are public only once pushed, by that name
    git(root, "checkout", "-q", "embargo/xsa-123")
    git(root, "checkout", "-qb", "maint/xsa-123")
    config.write_text(config.read_text().replace('embargo = "xsa-123"', 'maintenance = "xsa-123"'))
    git(root, "commit", "-qam", "Lift the embargo")
    assert refusal() == under
    git(root, "update-ref", "refs/remotes/origin/maint/xsa-123", "HEAD")  # pushed, and fetched
    assert refusal() == ""


@pytest.mark.skipif(not shutil.which("jj"), reason="needs jj")
def should_keep_from_the_public_storages_a_jj_merge_of_a_branch_under_embargo(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (settings := tmp_path / "jj.toml").write_text('user.name = "test"\nuser.email = "test@example.com"\n')
    monkeypatch.setenv("JJ_CONFIG", str(settings))
    (root / "xcraft.toml").write_text(REMOTE)
    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root)
    assert xcraft("branch", "embargo", "xsa-123", "--at", "master")[0] == 0
    git(root, "checkout", "-q", "embargo/xsa-123")
    git(root, "commit", "-q", "--allow-empty", "-m", "fix")
    git(root, "checkout", "-qb", "developer")
    git(root, "commit", "-q", "--allow-empty", "-m", "developer")
    git(root, "checkout", "-q", "master")
    git(root, "commit", "-q", "--allow-empty", "-m", "master")
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    for args in (["git", "init", "--colocate"], ["new", "master", "developer"]):
        subprocess.run(["jj", *args], cwd=root, capture_output=True, check=True)
    # the second parent of the working copy, which git does not have
    assert git(root, "rev-parse", "HEAD") == git(root, "rev-parse", "master")
    assert "on an embargo branch" in _refusal(root, monkeypatch)


def should_copy_to_the_private_storage_what_the_main_one_has(
    root: Path, monkeypatch: pytest.MonkeyPatch, build_signer: tuple[str, Path]
) -> None:
    garage("bucket", "create", bucket := f"xcraft-private-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    private = f'[remote.private]\ns3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "{bucket}"\n'
    (root / "xcraft.toml").write_text(f'{unsigned(REMOTE)}{private}trusted_keys = ["{build_signer[0]}"]\n')
    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root, fetched=True)
    monkeypatch.setenv("GNUPGHOME", str(build_signer[1]))
    # the release, in the main bucket
    assert xcraft("build")[0] == 0
    assert xcraft("push", "builds", "--key", build_signer[0], "--to", "main")[0] == 0
    # a fix of with-deps under embargo, built by its CI, which never fetched trivial, unchanged
    assert xcraft("branch", "embargo", "xsa-123", "--at", "master")[0] == 0
    git(root, "checkout", "-q", "embargo/xsa-123")
    edit(root, "fixed", name="with-deps")
    git(root, "commit", "-qam", "Fix with-deps")
    trees.forget()  # for a new command
    assert xcraft("build", "with-deps", "--final", "--key", build_signer[0])[0] == 0
    for build in root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial"):
        shutil.rmtree(build)
    # the sources only, without the builds
    code, output = xcraft("push", "sources", "--to", "private")
    assert code == 0, output
    assert "source archives and 0 builds copied" in output, output
    code, output = xcraft("push", "builds", "--final", "--key", build_signer[0], "--to", "private")
    assert code == 0, output
    # trivial copied from the main bucket, server-side, then with-deps uploaded
    assert "0 source archives and 1 builds copied" in output, output
    assert output.splitlines()[-1] == "1 pushed, 1 already in the remote storage", output
    project = Project.find()
    keys = cache_keys(project)
    private_storage = project.config.remote["private"]
    for name in ("trivial", "with-deps"):  # all those of the checkout, like any storage
        assert trees.tree_exists(private_storage, build_path(project, name, keys[name], build_signer[0]))
    # their dates read with the S3 credentials, as anonymous reads cannot, like those of xcraft mirror --from private
    manifest = f"{build_path(project, 'trivial', keys['trivial'], build_signer[0])}/{trees.MANIFEST}"
    assert remote.modified(private_storage, manifest)
    assert remote.modified(private_storage, f"{manifest}.missing") is None
    # nothing more the next time
    code, output = xcraft("push", "builds", "--final", "--key", build_signer[0], "--to", "private")
    assert "0 source archives and 0 builds copied" in output, output


def should_share_builds_between_checkouts_with_their_rpm_dependencies(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_signer: tuple[str, Path]
) -> None:
    """The builds are shared by the checkouts, whatever their paths, with what rpm generated for them, which a checkout
    fetching them all does not resolve again.
    """
    # CI selects its key without a private-key setting in the project.
    (root / "xcraft.toml").write_text(unsigned(REMOTE))
    monkeypatch.setenv("GNUPGHOME", str(build_signer[1]))
    assert xcraft("build")[0] == 0
    for what in ("builds", "resolutions"):  # those of the build environment, rather than resolving them again
        assert xcraft("push", "--key", build_signer[0], "--to", "main", what)[0] == 0
    recorded = {p.parts[-3]: p.read_text() for p in root.glob(".xcraft/cache/builds/*/*/*/*/rpm-deps.json")}
    assert set(recorded) == {"trivial", "with-deps"}
    # another checkout, elsewhere, with what is committed: the same keys, whatever the path
    other = tmp_path / "elsewhere" / "xcraft"
    shutil.copytree(root, other, ignore=shutil.ignore_patterns(".xcraft"))
    monkeypatch.setenv("XCRAFT_PROJECT", str(other))
    assert Project.find().id != Project(root, Project.find().config).id
    # resolving here, not reading what the other tests resolved, see conftest.py
    monkeypatch.setattr(resolution, "_run", getattr(resolution._run, "__wrapped__", resolution._run))
    code, output = xcraft("build")
    assert code == 0, output
    assert "created the developer key" in output  # of this checkout, for its builds
    assert output.splitlines()[-1] == "2 fetched"
    assert not (other / f".xcraft/logs/_resolve-{ARCH}.log").exists()
    assert {p.parts[-3]: p.read_text() for p in other.glob(".xcraft/cache/builds/*/*/*/*/rpm-deps.json")} == recorded


def should_push_what_it_can_and_report_the_rest(root: Path, tmp_path: Path) -> None:
    # an archive of its own
    archive = tmp_path / f"trivial-{secrets.token_hex(4)}.tar.gz"
    archive.write_text(archive.name)
    write_manifest(root / "base/trivial/sources", {archive.name: cache_source(Project.find().source_cache, archive)})
    # and one of a package not built, which the source cache has not, like those of the builds that failed, with the
    # same name as the one of trivial, which is pushed still
    write_manifest(root / "base/with-deps/sources", {archive.name: "0" * 64})
    assert xcraft("build", "trivial")[0] == 0
    code, output = xcraft("push", "--to", "main")
    # all that can be pushed, and then what could not
    assert code == 1
    assert f"↑ {archive.name}\n1 pushed, 0 already in the remote storage\n↑ trivial\n1 pushed, 0 already" in output
    # the pages of what was pushed only: xcraft push index makes them all
    assert output.endswith(
        "already in the remote storage\n"  # the resolutions, which the other tests may have pushed
        f"not in the source cache: {archive.name}; not built: with-deps"
    )
    assert re.search(r"^resolutions: \d+ pushed, \d+ already in the remote storage$", output, re.MULTILINE)
    assert f'href="{archive.name}"' in page(f".xcraft/sources/{sha256_of(archive)}/")
    assert xcraft("push", "sources", "trivial", "--check", "--to", "main")[0] == 0


def should_not_reuse_resolutions_of_other_package_contents(root: Path, tmp_path: Path) -> None:
    """The resolutions of the storage are of the pins they were made with: neither an update pinning other contents
    of the same versions, nor another machine with the lock it made, get those of the former contents.
    """
    # two RPMs of the same name, version and architecture, the second requiring a package whose source is locked
    rpms = toypayloads(tmp_path, {"a": False, "b": True})
    shutil.copytree(rpms / "a", repo := tmp_path / "repo")
    config = REMOTE.replace('"bash", "bzip2"', '"toypayload", "bash", "bzip2"')
    config = config.replace("[publish]\n", '[publish]\nextra = ["toyrun"]\n')
    (root / "xcraft.toml").write_text(f'{config}\n[repos.payload]\nbaseurl = "file://{repo}/"\ngpgcheck = false\n')
    assert xcraft("build", "--ids")[0] == 0
    sources = load_lock(Project.find()).sources
    assert xcraft("push", "resolutions")[0] == 0
    # published again: the update pins it again, from the repositories rather than the storage
    shutil.rmtree(repo)
    shutil.copytree(rpms / "b", repo)
    code, output = xcraft("lock", "--update", "toypayload")
    assert code == 0, output
    assert "updated checksums without changing versions: toypayload" in output
    project = Project.find()
    lock = load_lock(project)
    assert lock.sources == sources
    assert lock.binaries[ARCH]["toypayload"].sha256 == sha256_of(next((rpms / "b").rglob("*.rpm")))
    assert "toyrun" in lock.image[ARCH]
    # another machine, with the lock updated, and the resolutions of the former contents in the storage
    locked = (root / "xcraft.lock").read_bytes()
    shutil.rmtree(project.state / "cache/resolved")
    code, output = xcraft("build", "--dry-run", "--locked")
    assert code == 0, output
    assert (root / "xcraft.lock").read_bytes() == locked


def should_fetch_resolutions_rather_than_resolving_again(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # resolving here, not reading what the other tests resolved, see conftest.py
    monkeypatch.setattr(resolution, "_run", getattr(resolution._run, "__wrapped__", resolution._run))
    # build roots of their own, not those of the other tests, which share the storage, which the version of trivial
    # changes: with-deps requires one
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(
        spec.read_text().replace("BuildArch: noarch", f"BuildArch: noarch\nProvides: t-{secrets.token_hex(4)}")
    )
    deps = root / "base/with-deps/with-deps.spec"
    deps.write_text(deps.read_text().replace("BuildRequires: trivial", "BuildRequires: trivial >= 1.0"))

    def pushed() -> str:
        """Push the resolutions, like CI."""
        code, output = xcraft("push", "resolutions", "--to", "main")
        assert code == 0, output
        return output

    assert re.search(r"^resolutions: [1-9]\d* pushed", pushed(), re.MULTILINE)
    assert re.search(r"^resolutions: 0 pushed", pushed(), re.MULTILINE)
    resolved, log = root / ".xcraft/cache/resolved", root / f".xcraft/logs/_resolve-{ARCH}.log"
    before = {c: c.read_bytes() for c in resolved.rglob("*.json")}
    # another release of trivial: other keys, resolved, which the storage gets too
    spec.write_text(spec.read_text().replace("Release: 1%{?dist}", "Release: 2%{?dist}"))
    assert re.search(r"^resolutions: [1-9]\d* pushed", pushed(), re.MULTILINE)
    caches = sorted(c for c in resolution.resolutions_read() if c.is_relative_to(resolved))
    # one resolved for that release: of this test only, with its trivial
    added = next(c for c in caches if c not in before)

    def new_checkout() -> str:
        """Run xcraft status like in a new checkout, without the resolutions."""
        shutil.rmtree(resolved)
        log.unlink(missing_ok=True)
        code, output = xcraft("status")
        assert code == 0, output
        return output

    # fetched, signed, rather than resolved, by a new checkout
    new_checkout()
    assert not log.exists()
    assert sorted(resolved.rglob("*.json")) == caches
    # resolved, when what the storage has is not what was signed
    project = Project.find()
    (tampered := root / "tampered.json").write_text("{}")
    storage, tree = remote.storages(project)[0], resolution.remote_tree(added)
    remote.upload(storage, f"{trees.read_tree(storage, tree)[0]}/{added.name}", tampered)
    assert "the resolutions of the remote storage can't be loaded" in new_checkout()
    assert log.exists()
    assert sorted(resolved.rglob("*.json")) == caches


def should_list_the_pushed_builds_in_browsable_pages(root: Path) -> None:
    assert xcraft("build", "trivial")[0] == 0
    assert xcraft("push", "builds", "trivial", "--to", "main")[0] == 0
    # browsable, as the storage does not list directories
    assert 'href=".xcraft/"' in page("")
    assert 'href="builds/"' in page(".xcraft/")
    signer = key_signer(Project.find())
    assert signer
    assert 'href="trivial/"' in page(f".xcraft/builds/{signer.key}/{ARCH}/")
    # with the size of all that is below them and the date of the newest file, from their pages when only their
    # parent is listed
    assert re.search(
        r'href="builds/">builds/</a></td><td data-k="[1-9]\d*"[^>]*>[\d.]+ \w+</td><td data-k="\d{4}-', page(".xcraft/")
    )
    assert xcraft("push", "index", "--to", "main")[1].endswith(" pages\n")


def should_fetch_pushed_builds_rather_than_building_them(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert xcraft("build", "trivial")[0] == 0
    assert (
        xcraft("push", "builds", "trivial", "--to", "main")[1]
        == "↑ trivial\n1 pushed, 0 already in the remote storage\n"
    )
    assert xcraft("push", "builds", "--to", "main") == (
        1,
        "0 pushed, 1 already in the remote storage\nnot built: with-deps",
    )

    # a fresh checkout downloads it, with xcraft fetch, or instead of building it
    shutil.rmtree(root / ".xcraft/cache/builds")
    assert xcraft("fetch", "builds") == (0, "↓ trivial\n1 fetched, 0 already cached, 1 not in the remote storage\n")
    shutil.rmtree(root / ".xcraft/cache/builds")
    # shown so, unless --local
    for args, state in (((), "fetchable"), (("--local",), "missing")):
        code, output = xcraft("status", *args)
        assert code == 0, output
        assert {line.split()[0]: line.split()[2] for line in output.splitlines()[:-1]} == {
            "trivial": state,
            "with-deps": "missing",
        }
    assert xcraft("build", "with-deps", "--dry-run")[1].splitlines()[:2] == ["fetch    trivial", "build    with-deps"]
    assert xcraft("build", "with-deps", "--dry-run", "--fetch=none")[1].splitlines()[:2] == [
        "build    trivial",
        "build    with-deps",
    ]
    monkeypatch.setenv("CI", "true")  # the steps, in the output
    code, output = xcraft("build", "with-deps")
    monkeypatch.delenv("CI")
    assert code == 0, output
    assert results(output)[0] == "↓ trivial fetched"
    assert results(output)[-1] == "1 built, 1 fetched"
    assert "✓ with-deps built" in output  # but trivial, fetched rather than built
    (fetched,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial")
    assert list(fetched.glob("*/RPMS/noarch/trivial-1.0-1+b1.xcpng8.99.noarch.rpm"))
    # built, even though the storage has it
    shutil.rmtree(fetched)
    code, output = xcraft("build", "trivial", "--fetch=none")
    assert code == 0, output
    assert output.splitlines()[-1] == "1 built"


def should_fetch_only_the_builds_others_are_built_against(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # trivial and other in the storage, with-deps, built against trivial, not yet
    lock = (root / "xcraft.lock").read_text()
    write_spec(root, "other")
    assert xcraft("build", "trivial", "other")[0] == 0
    assert xcraft("push", "builds", "trivial", "other", "--to", "main")[0] == 0
    shutil.rmtree(root / ".xcraft/cache/builds")
    # without what rpm generated for trivial in the lock: fetched for with-deps, it changes the key of with-deps
    (root / "xcraft.lock").write_text(lock)
    signer = key_signer(Project.find())  # of [sign], which built and pushed them
    assert signer
    builds = root / ".xcraft/cache/builds" / signer.key / ARCH
    # only trivial is fetched, for the build of with-deps
    code, output = xcraft("build", "--dry-run", "--fetch=needed")
    assert code == 0, output
    assert output.splitlines() == [
        "fetch    trivial",
        "build    with-deps",
        "1 to build, 1 to fetch, 1 in the remote storage",
    ]
    monkeypatch.setenv("CI", "true")  # the steps, in the output
    code, output = xcraft("build", "--fetch=needed")
    monkeypatch.delenv("CI")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == [
        "↓ trivial fetched",
        "✓ with-deps built",
        "1 built, 1 fetched, 1 stored",
    ]
    assert sorted(p.name for p in builds.iterdir()) == ["trivial", "with-deps"]
    # the build in the storage only is there already
    assert xcraft("push", "builds", "--to", "main") == (0, "↑ with-deps\n1 pushed, 2 already in the remote storage\n")
    # nothing to fetch, with all in the storage
    shutil.rmtree(root / ".xcraft/cache/builds")
    assert xcraft("build", "--fetch=needed") == (0, "3 stored\n")
    assert not builds.exists() or not list(builds.iterdir())
    # but those it lost files of
    storage, keys = Project.find().config.remote["main"], cache_keys(Project.find())
    directory, files = trees.read_tree(storage, build_path(Project.find(), "other", keys["other"], signer.key))
    remote.delete(storage, [f"{directory}/{next(f for f in files if f.startswith('RPMS/'))}"])
    code, output = xcraft("build", "--dry-run", "--fetch=needed")
    assert code == 0, output
    assert output.splitlines() == ["build    other", "1 to build, 2 in the remote storage"]
    code, output = xcraft("build", "--fetch=needed")
    assert code == 0, output
    assert output.splitlines()[-1] == "1 built, 2 stored"
    assert xcraft("push", "builds", "--to", "main") == (0, "↑ other\n1 pushed, 2 already in the remote storage\n")
    # and those it cannot fetch, like corrupted: not built without them
    directory, files = trees.read_tree(storage, build_path(Project.find(), "trivial", keys["trivial"], signer.key))
    remote.upload(storage, f"{directory}/{next(f for f in files if f.startswith('RPMS/'))}", root / "xcraft.toml")
    spec = root / "base/with-deps/with-deps.spec"
    spec.write_text(f"# changed\n{spec.read_text()}")
    code, output = xcraft("build", "--fetch=needed")
    assert code == 1, output
    assert "✗ with-deps: required builds not fetched from the remote storage: trivial" in output


def should_wait_for_the_packages_a_fetched_build_comes_to_need(root: Path) -> None:
    # trivial, which with-deps is built against, needs /usr/bin/toyrun, by its script, which rpm finds: provided
    # upstream by toyrun-bin, in the storage only, without what rpm generated for it in the lock
    needs_toyrun(root)
    lock = (root / "xcraft.lock").read_text()
    assert xcraft("build", "trivial")[0] == 0
    assert xcraft("push", "builds", "trivial", "--to", "main")[0] == 0
    shutil.rmtree(root / ".xcraft/cache/builds")
    (root / "xcraft.builds").unlink()
    (root / "xcraft.lock").write_text(lock)
    # toyrun-bin, a name of ours too, which with-deps needs once trivial is fetched for its build; with-deps, longer to
    # build by a former build, starts first
    write_spec(root, "toyrun-bin", files="/usr/bin/toyrun")
    assert Project.find().deps["with-deps"] == {"trivial"}
    (former := Project.find().state / f"cache/builds/former/{ARCH}/with-deps/key/build.log").parent.mkdir(parents=True)
    former.write_text("real\t2m0.000s\n")
    code, output = xcraft("build", "toyrun-bin", "with-deps", "--jobs", "1")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == [
        "↓ trivial fetched",
        "✓ toyrun-bin built",
        "✓ with-deps built",
        "2 built, 1 fetched",
    ]


def should_fetch_what_the_builds_a_build_needs_wait_for(root: Path) -> None:
    # trivial, which with-deps is built against, waits for xtool, of ours, in the storage only, providing what its
    # script needs
    needs_xtool(root)
    assert xcraft("build", "xtool")[0] == 0
    assert xcraft("push", "builds", "xtool", "--to", "main")[0] == 0
    shutil.rmtree(root / ".xcraft/cache/builds")
    assert xcraft("build", "trivial", "--fetch=none")[0] == 0
    assert xcraft("push", "builds", "trivial", "--to", "main")[0] == 0
    locks = {name: (root / name).read_text() for name in ["xcraft.lock", "xcraft.builds"]}
    # even when trivial is not built with it
    code, output = xcraft("build", "with-deps", "--fetch=needed", "--no-deps")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == [
        "↓ xtool fetched",
        "✓ with-deps built",
        "1 built, 1 fetched",
    ]
    # or when trivial is in the storage too, not cached: found to wait for xtool once fetched
    shutil.rmtree(root / ".xcraft/cache/builds")
    for name, text in locks.items():
        (root / name).write_text(text)
    code, output = xcraft("build", "xtool", "with-deps", "--fetch=needed", "--jobs", "1")
    assert code == 0, output
    assert [line.split(" in ")[0] for line in results(output)] == [
        "↓ trivial fetched",
        "↓ xtool fetched",
        "✓ with-deps built",
        "1 built, 2 fetched",
    ]


def ccache_hits(cache: Path) -> int:
    """Return how many compilations were found in the compiler cache `cache`."""
    container.run(
        Project.find(),
        "test-ccache",
        f"{ccache.INSTALL} && CCACHE_DIR=/cache ccache --print-stats",
        volumes=[f"{cache}:/cache"],
        install=True,
    )
    log = (Project.find().state / "logs/_test-ccache.log").read_text()
    stats = {k: int(v) for k, v in (line.split("\t") for line in log.splitlines() if "\t" in line)}
    return stats["direct_cache_hit"] + stats["preprocessed_cache_hit"]


def should_share_compiler_caches_through_the_storage(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_signer: tuple[str, Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    (root / "xcraft.toml").write_text(unsigned(REMOTE))
    monkeypatch.setenv("GNUPGHOME", str(build_signer[1]))
    options = ["--key", build_signer[0]]  # like CI, with the key of the builds of the storage
    write_spec(root, "compiled", files="/usr/lib/compiled/t.o")
    spec = root / "base/compiled/compiled.spec"
    build = "%build\necho 'int f(void) { return 0; }' > t.c\ngcc -c t.c -o t.o\n"
    spec.write_text(
        spec.read_text()
        .replace("BuildArch: noarch\n", "BuildRequires: gcc\n")
        .replace("%install\n", build + "%install\n")
        .replace("touch %{buildroot}/usr/lib/compiled/t.o", "cp t.o %{buildroot}/usr/lib/compiled/t.o")
    )
    assert xcraft("build", "compiled")[0] == 0
    cache = root / ".xcraft/ccache/compiled"
    results = sorted(cache.rglob("*R"))  # the results of the compilations
    assert results

    def levels() -> set[int]:
        return {path.read_bytes()[5] for path in cache.rglob("*R")}  # in the header of ccache's entries

    assert levels() == {1}  # ccache's, for the builds

    def push() -> list[str]:
        """Push the cache, and return the entries uploaded."""
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="xcraft"):
            assert xcraft("push", "ccache", "compiled", "--to", "main", *options) == (0, "↑ compiled\n1 pushed\n")
        return sorted(m.split(f"/{tree}/")[1] for m in caplog.messages if m.startswith("uploading ") and tree in m)

    tree = f".xcraft/ccache/9.0/{ARCH}/compiled"
    storage = Project.find().config.remote["main"]
    entries = [p.relative_to(cache).as_posix() for p in results]
    dates = {p: p.stat().st_mtime for p in cache.rglob("*") if p.is_file()}
    assert set(entries) <= set(push())
    # compressed again in place, once, with the dates which tell the entries of the last build
    assert levels() == {ccache.LEVEL}
    assert {p: p.stat().st_mtime for p in dates} == dates
    # an object by entry, in a signed tree, with a page, but not its directories, too many
    stored = trees.read_manifest(storage, tree, trusted=dev_signer(Project.find()))
    assert set(entries) <= stored.keys()
    assert sorted(remote.listing(storage, f"{tree}/")) == sorted([*stored, trees.MANIFEST])
    assert 'href="manifest.asc"' in page(f"{tree}/")
    assert 'href="compiled/"' in page(f".xcraft/ccache/9.0/{ARCH}/")
    with pytest.raises(urllib.error.HTTPError):
        page(f"{tree}/{entries[0].split('/')[0]}/")
    # only what the storage does not have is uploaded, and compressed: nothing
    files = {p: p.stat().st_ino for p in cache.rglob("*") if p.is_file()}
    assert push() == []
    assert {p: p.stat().st_ino for p in files} == files
    shutil.rmtree(cache)
    assert xcraft("fetch", "ccache", "compiled") == (0, "↓ compiled\n1 fetched\n")
    assert sorted(cache.rglob("*R")) == results
    assert levels() == {ccache.LEVEL}  # compressed again, for smaller transfers
    # a fetch adds what the local cache misses to it
    (results[0]).unlink()
    (cache / "local").write_text("kept")
    assert xcraft("fetch", "ccache", "compiled") == (0, "↓ compiled\n1 fetched\n")
    assert sorted(cache.rglob("*R")) == results
    assert (cache / "local").read_text() == "kept"
    (cache / "local").unlink()
    # a build without a compiler cache gets the one of the remote storage, and uses it, unless --fetch=none
    for release, options, hits in (("2", ["--fetch=none"], 0), ("3", [], 1)):
        shutil.rmtree(cache)
        spec.write_text(re.sub(r"Release: \d+", f"Release: {release}", spec.read_text()))
        assert xcraft("build", "compiled", *options)[0] == 0
        assert ccache_hits(cache) == hits
    # signed by a developer's key, trusting no build key but theirs
    (root / "xcraft.toml").write_text(re.sub(r"trusted_keys = \[.*?\]", "trusted_keys = []", unsigned(REMOTE)))
    assert xcraft("push", "ccache", "compiled", "--to", "main") == (0, "↑ compiled\n1 pushed\n")
    shutil.rmtree(cache)
    assert xcraft("fetch", "ccache", "compiled") == (0, "↓ compiled\n1 fetched\n")
    # of its release only: the branches of another one build other packages
    toml = root / "xcraft.toml"
    toml.write_text(toml.read_text().replace('release = "9.0"', 'release = "9.1"'))
    assert xcraft("fetch", "ccache", "compiled") == (0, "0 fetched\n")


def should_refuse_to_push_compiler_caches_without_a_signing_key(root: Path) -> None:
    (root / "xcraft.toml").write_text(unsigned(REMOTE))
    cache = root / ".xcraft/ccache/trivial/0"
    cache.mkdir(parents=True)
    (cache / "entry").write_text("cached")
    # refused before anything is uploaded, which no manifest would list
    code, output = xcraft("push", "ccache", "trivial", "--to", "main")
    assert code == 1
    assert "no key to sign uploads" in output
    storage = Project.find().config.remote["main"]
    assert not remote.listing(storage, f".xcraft/ccache/9.0/{ARCH}/trivial/")


def should_push_only_the_compiler_cache_entries_of_the_last_build(root: Path, tmp_path: Path) -> None:
    write_spec(root, "compiled", files="/usr/lib/compiled/t.o")
    spec = root / "base/compiled/compiled.spec"
    template = (
        spec.read_text()
        .replace("BuildArch: noarch\n", "BuildRequires: gcc\n")
        .replace("touch %{buildroot}/usr/lib/compiled/t.o", "cp t.o %{buildroot}/usr/lib/compiled/t.o")
    )
    cache = root / ".xcraft/ccache/compiled"

    def build(release: str, value: str) -> None:
        compile_ = f"%build\necho 'int f(void) {{ return {value}; }}' > t.c\ngcc -c t.c -o t.o\n"
        spec.write_text(
            template.replace("Release: 1", f"Release: {release}").replace("%install\n", compile_ + "%install\n")
        )
        assert xcraft("build", "compiled", "--fetch=none")[0] == 0

    build("1", "1")
    build("2", "2")
    first, second = sorted(cache.rglob("*R"), key=lambda path: path.stat().st_mtime)
    # only a hit on the second: its entries only are pushed, with their last use
    build("3", "2")
    assert ccache_hits(cache) == 1
    assert xcraft("push", "ccache", "compiled", "--to", "main") == (0, "↑ compiled\n1 pushed\n")
    shutil.rmtree(cache)
    assert xcraft("fetch", "ccache", "compiled") == (0, "↓ compiled\n1 fetched\n")
    assert sorted(cache.rglob("*R")) == [second]  # not first, of the first build
    assert first != second
    # the next push deletes what the last build did not use, and what a push interrupted before its manifest left
    storage = Project.find().config.remote["main"]
    tree = f".xcraft/ccache/9.0/{ARCH}/compiled"
    remote.upload(storage, f"{tree}/orphan", spec)
    build("4", "4")
    # nor what a fetch after the last build gets
    second.unlink()
    assert xcraft("fetch", "ccache", "compiled") == (0, "↓ compiled\n1 fetched\n")
    assert second.exists()
    assert xcraft("push", "ccache", "compiled", "--to", "main") == (0, "↑ compiled\n1 pushed\n")
    stored = trees.read_manifest(storage, tree, trusted=dev_signer(Project.find()))
    assert second.relative_to(cache).as_posix() not in stored
    assert sorted(remote.listing(storage, f"{tree}/")) == sorted([*stored, trees.MANIFEST])
    # the archive of a cache of an older xcraft is not an entry
    (tmp_path / "compiled.ccache").write_text("archive")
    trees.upload_tree(storage, tree, tmp_path, ["compiled.ccache"], signer=release_signer(Project.find()))
    shutil.rmtree(cache)
    assert xcraft("fetch", "ccache", "compiled") == (0, "↓ compiled\n1 fetched\n")
    assert not (cache / "compiled.ccache").exists()


class _Keyring(KeyringBackend):
    """A keyring in memory, rather than the developer's."""

    priority = properties.classproperty(lambda _: 1.0)

    def __init__(self) -> None:
        super().__init__()
        self.passwords: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.passwords.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.passwords[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        if not self.passwords.pop((service, username), None):
            raise PasswordDeleteError(username)


def should_store_checked_credentials_in_the_keyring(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keyring.core, "_keyring_backend", stored := _Keyring())
    given = remote.Credentials(os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"])
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    config = Project.find().config.remote
    archive = tmp_path / f"source-{secrets.token_hex(4)}"
    archive.write_text("source archive")
    path = source_path(archive.name, sha256_of(archive))
    with pytest.raises(remote.RemoteError, match="xcraft login"):
        remote.upload(config["dev"], path, archive)
    assert "no S3 credentials 'http://localhost" in xcraft("doctor")[1]
    # checked before being stored
    result = runner.invoke(app, ["login"], input=f"{given.key}\nwrong\n")
    assert result.exit_code == 1
    assert not stored.passwords
    result = runner.invoke(app, ["login"], input=f"{given.key}\n{given.secret}\n")
    assert result.exit_code == 0, result.output
    assert f"credentials '{config['dev'].s3_endpoint}' in the keyring" in result.output
    # those of the server, for its buckets: the dev one, and the main one, with the rights of the key
    remote.upload(config["dev"], path, archive)
    remote.upload(config["main"], path, archive)
    assert "S3 credentials 'http://localhost:" in xcraft("doctor")[1]
    assert ", from the keyring" in xcraft("doctor")[1]
    assert xcraft("logout")[1].endswith(" removed\n")
    assert "no credentials '" in xcraft("logout")[1]
    assert not stored.passwords


def should_share_the_credentials_of_the_remotes_of_the_same_name(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyring.core, "_keyring_backend", stored := _Keyring())
    given = remote.Credentials(os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"])
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    # the main bucket on another endpoint of the same server, like another port, with the same key as the dev one
    toml, main = root / "xcraft.toml", f's3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "xcraft"\n'
    assert main in toml.read_text()
    toml.write_text(
        toml.read_text()
        .replace(main, main.replace("localhost", "127.0.0.1") + 'credentials = "test"\n')
        .replace('bucket = "xcraft-dev"\n', 'bucket = "xcraft-dev"\ncredentials = "test"\n')
    )
    result = runner.invoke(app, ["login"], input=f"{given.key}\n{given.secret}\n")
    assert result.exit_code == 0, result.output
    assert "credentials 'test' in the keyring" in result.output
    assert "dev, xcraft-dev: readable" in result.output
    assert "main, xcraft: readable" in result.output
    assert list(stored.passwords) == [("xcraft", "test")]
    config = Project.find().config.remote
    assert remote.credentials(config["main"].credentials_name) == given._replace(source="keyring")
    assert "S3 credentials 'test', from the keyring" in xcraft("doctor")[1]


def should_not_ask_developers_for_the_credentials_of_ci_storage(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyring.core, "_keyring_backend", _Keyring())
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    # the main bucket, of trusted_keys, on a server of its own: CI's only, which the developers do not push to
    toml, main = root / "xcraft.toml", f's3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "xcraft"\n'
    assert main in toml.read_text()
    toml.write_text(toml.read_text().replace(main, main.replace("localhost", "127.0.0.1")))
    output = xcraft("doctor")[1]
    assert f"no S3 credentials 'http://localhost:{S3_PORT}'" in output  # the dev bucket's
    assert "127.0.0.1" not in output


def should_build_locally_when_the_storage_is_unavailable(root: Path) -> None:
    port = free_port()  # of no server
    (root / "xcraft.toml").write_text(REMOTE.replace(str(WEB_PORT), str(port)))
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert (
        f"the remote storage is unavailable, so no more builds are fetched from it: http://xcraft-dev.web.garage.localhost:{port}/"
        in output
    )
    assert output.splitlines()[-1] == "1 built"


def should_refuse_to_push_without_credentials(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    # not the build the other tests pushed: the same key everywhere
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello"', 'echo "no credentials"'))
    assert xcraft("build", "trivial")[0] == 0
    code, output = xcraft("push", "builds", "trivial", "--to", "main")
    assert code == 1
    # the operation, and where credentials come from, in the box of the error, wrapped
    message = " ".join(re.sub("[│╭╮╰╯─]", " ", output).split())
    assert re.search(
        r"the S3 credentials 'http://localhost:\d+' are missing, so it's impossible to write \d+ files in xcraft",
        message,
    ), message
    assert "run xcraft login" in message


def should_not_push_builds_made_without_their_tests(root: Path) -> None:
    # not the build the other tests pushed: the same key everywhere
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello"', 'echo "without its tests"'))
    assert xcraft("build", "trivial")[0] == 0
    # like the final builds an earlier xcraft made with --nocheck: the final builds run the tests now
    (build,) = root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*")
    (build / "nocheck").touch()
    code, output = xcraft("push", "builds", "trivial", "--to", "main")
    assert code == 1
    assert "built without their tests, with --nocheck, not pushed: trivial\n" in output
    assert output.endswith("not built: trivial")


def should_keep_trees_complete_when_uploaded_concurrently(
    s3: dict[str, str], build_signer: tuple[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uploads of other files as the same tree, like the build of a key made on two machines at once, leave it
    complete, as its last manifest says, and a reader of the other one gets its files.
    """
    for name, value in s3.items():
        monkeypatch.setenv(name, value)
    signer = Signer(*build_signer)
    storage = Remote(
        url=f"http://xcraft-dev.web.garage.localhost:{WEB_PORT}",
        s3_endpoint=f"http://localhost:{S3_PORT}",
        bucket="xcraft-dev",
        trusted_keys=[signer.key],
    )
    prefix = f".xcraft/builds/race/{secrets.token_hex(4)}"
    for host in ("a", "b", "c"):
        (tmp_path / host).mkdir()
        (tmp_path / host / "build.log").write_text(f"built on {host}\n")

    def read(dest: str) -> str:
        trees.forget()  # as another command
        assert trees.download_tree(storage, prefix, tmp_path / dest)
        return (tmp_path / dest / "build.log").read_text()

    write = trees.write_manifest

    # a, its files uploaded, waits for b to complete the tree
    def raced(
        target: Remote,
        path: str,
        manifest: dict[str, str],
        *,
        signer: Signer | None,
        root: str | None = None,
        sizes: dict[str, int] | None = None,
    ) -> None:
        monkeypatch.setattr(trees, "write_manifest", write)
        trees.upload_tree(storage, prefix, tmp_path / "b", ["build.log"], signer=signer)
        assert read("read-b") == "built on b\n"
        write(target, path, manifest, signer=signer, root=root, sizes=sizes)

    monkeypatch.setattr(trees, "write_manifest", raced)
    trees.upload_tree(storage, prefix, tmp_path / "a", ["build.log"], signer=signer)
    assert read("read-a") == "built on a\n"

    # one interrupted before its manifest leaves the tree as it was
    def interrupted(*_: object, **__: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(trees, "write_manifest", interrupted)
    with pytest.raises(KeyboardInterrupt):
        trees.upload_tree(storage, prefix, tmp_path / "c", ["build.log"], signer=signer)
    monkeypatch.setattr(trees, "write_manifest", write)
    assert read("read-after") == "built on a\n"

    # the trees of older versions, with their files in them, and not a generation of other files
    remote.upload(storage, f"{prefix}/build.log", tmp_path / "c" / "build.log")
    digest = sha256_of(tmp_path / "c" / "build.log")
    trees.write_manifest(storage, prefix, {"build.log": digest}, signer=signer)
    assert read("read-old") == "built on c\n"
    trees.write_manifest(storage, prefix, {"build.log": digest}, signer=signer, root=f"{prefix}/{'0' * 64}")
    trees.forget()
    assert not trees.tree_exists(storage, prefix)


@pytest.mark.parametrize("href", ["{outside}", "repodata/../../outside", "../outside", "repodata/sub/../../../x"])
def should_reject_upstream_metadata_pointing_out_of_its_directory(
    href: str, s3: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unsigned metadata of the copy cannot write out of its work directory, even when it cannot be read."""
    for name, value in s3.items():
        monkeypatch.setenv(name, value)
    storage = Remote(
        url=f"http://xcraft-dev.web.garage.localhost:{WEB_PORT}",
        s3_endpoint=f"http://localhost:{S3_PORT}",
        bucket="xcraft-dev",
    )
    (outside := tmp_path / "outside").write_text("kept")
    directory = f"evil-{secrets.token_hex(4)}"
    (repomd := tmp_path / "repomd.xml").write_text(
        '<repomd xmlns="http://linux.duke.edu/metadata/repo">'
        f'<data type="primary"><location href="{href.format(outside=outside)}"/></data></repomd>'
    )
    prefix = f"{upstream_copy.PREFIX}/{directory}"
    remote.upload(storage, f"{prefix}/repodata/repomd.xml", repomd)
    remote.upload(storage, f"{prefix}/{outside.name}", repomd)
    try:
        with pytest.raises(upstream_copy.UpstreamError, match="invalid metadata location"):
            upstream_copy.read(storage, directory, tmp_path / "work" / "deep")
        assert outside.read_text() == "kept"
        assert [p.name for p in (tmp_path / "work").rglob("*") if p.is_file()] == ["repomd.xml"]
    finally:
        remote.delete(storage, [f"{prefix}/repodata/repomd.xml", f"{prefix}/{outside.name}"])


def should_reject_upstream_metadata_it_cannot_decode(
    s3: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in s3.items():
        monkeypatch.setenv(name, value)
    storage = Remote(
        url=f"http://xcraft-dev.web.garage.localhost:{WEB_PORT}",
        s3_endpoint=f"http://localhost:{S3_PORT}",
        bucket="xcraft-dev",
    )
    directory = f"damaged-{secrets.token_hex(4)}"
    for i, (pattern, damaged) in enumerate(
        [
            ("repomd.xml", lambda data: data.replace(b'type="filelists"', b'type="other-kind"')),
            ("*-primary.xml.gz", lambda data: data[:-12]),  # truncated
            ("*-primary.xml.gz", lambda data: data[:10] + b"\xff" * 40),  # of no deflate block
            ("*-primary.xml.gz", lambda _: b"not gzip"),
        ]
    ):
        repodata.write(tmp_path / "made", {})
        path = next((tmp_path / "made/repodata").glob(pattern))
        path.write_bytes(damaged(path.read_bytes()))
        remote.transfer(
            storage,
            {f"{upstream_copy.PREFIX}/{directory}/repodata/{f.name}": f for f in path.parent.iterdir()},
        )
        try:
            with pytest.raises(upstream_copy.UpstreamError, match="cannot read the metadata of"):
                upstream_copy.read(storage, directory, tmp_path / f"work-{i}")
        finally:
            files = [f"{upstream_copy.PREFIX}/{directory}/repodata/{f.name}" for f in path.parent.iterdir()]
            remote.delete(storage, files)


def _copied(storage: Remote, directory: str, work: Path) -> dict[str, str]:
    """Return the packages of the metadata of the upstream copy `directory` of `storage`, by SHA-256."""
    prefix = f"{upstream_copy.PREFIX}/{directory}"
    assert remote.download(storage, f"{prefix}/repodata/repomd.xml", work / "repodata/repomd.xml")
    for href in repodata.files((work / "repodata/repomd.xml").read_bytes()).values():
        assert remote.download(storage, f"{prefix}/{href}", work / href)
    return {digest: repodata.location(e) for digest, e in (repodata.read(work) or {}).items()}


@contextlib.contextmanager
def _new_store() -> Generator[None]:
    """Give the commands an empty store of pinned packages, like on a new machine, in a volume removed after them."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pinned, "VOLUME", volume := f"xcraft-pinned-test-{os.getpid()}-{secrets.token_hex(4)}")
        patch.setattr(pinned, "_checked", set())
        try:
            yield
        finally:
            subprocess.run(["podman", "volume", "rm", "-f", volume], check=False, capture_output=True)


def _pins_from_the_copy(caplog: pytest.LogCaptureFixture) -> None:
    """Check that a new machine gets the pinned packages from the upstream copy, with its metadata, without the
    upstream repositories, nor a container.
    """
    pins = pinned.pins(Project.find())
    with _new_store():
        with caplog.at_level(logging.DEBUG, logger="xcraft"):
            repo = pinned.repository(Project.find())
        assert not [m for m in caplog.messages if m.startswith("running ") and ("pin.py" in m or "createrepo" in m)]
        files = {pinned.file_name(n, p) for n, p in pins.items()}
        assert {repodata.location(e) for e in (repodata.read(repo) or {}).values()} == files
        assert {f.name for f in repo.glob("*.rpm")} == files
    caplog.clear()


def should_copy_the_pinned_upstream_packages_to_the_storage_once(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The pinned upstream packages are copied to the storage once, with their metadata, and publishing copies them
    from there rather than uploading them.
    """
    (root / "xcraft.toml").write_text(f'{REMOTE}extra = ["bc"]\n')
    storage = Project.find().config.remote["dev"]
    prefix = upstream_copy.PREFIX

    def clean() -> None:  # the copy of the bucket, which the other tests share
        if files := remote.listing(storage, f"{prefix}/"):
            remote.delete(storage, [f"{prefix}/{f}" for f in files])

    clean()
    try:
        # dnf only gets the copies the storages have: rather than ignoring them, with a message
        assert "[xcraft-upstream-dev]" not in upstream_copy.repo_file(Project.find())
        assert xcraft("build", "--ids")[0] == 0  # the lock, with bc
        code, output = xcraft("push", "upstream", "--to", "dev")
        assert code == 0, output
        assert "[xcraft-upstream-dev]" in upstream_copy.repo_file(Project.find())
        # browsable, like the other trees of the storage
        assert remote.exists(storage, f"{prefix}/{remote.INDEX}")
        assert remote.exists(storage, f"{prefix}/{ARCH}/{remote.INDEX}")
        pins = pinned.pins(Project.find())
        assert _copied(storage, ARCH, tmp_path / "1") == {p.sha256: pinned.file_name(n, p) for n, p in pins.items()}
        assert set(remote.listing(storage, f"{prefix}/{ARCH}/")) >= {pinned.file_name(n, p) for n, p in pins.items()}
        _pins_from_the_copy(caplog)
        # the source packages of what is published, not of the build environment, as [publish] build is false
        bc = pins["bc"]
        assert f"bc-{bc.evr.split(':')[-1]}.src.rpm" in _copied(storage, "Source", tmp_path / "2").values()
        # nothing to copy again, even during a build
        with caplog.at_level(logging.DEBUG, logger="xcraft"), (root / ".xcraft/lock").open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # as a build does
            code, output = xcraft("push", "upstream", "--to", "dev")
        assert code == 0, output
        assert not [m for m in caplog.messages if m.startswith(("uploading ", "copying "))]
        # metadata updated meanwhile without bc, which the next push adds again, alone
        work = tmp_path / "3"
        _copied(storage, ARCH, work)
        entries = {repodata.location(e): e for e in (repodata.read(work) or {}).values()}
        repodata.write(work, {f: e for f, e in entries.items() if not f.startswith("bc-")})
        for f in sorted((work / "repodata").iterdir(), key=lambda f: f.name == "repomd.xml"):
            remote.upload(storage, f"{prefix}/{ARCH}/repodata/{f.name}", f)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="xcraft"):
            code, output = xcraft("push", "upstream", "--to", "dev")
        assert code == 0, output
        uploads = [m.split(" to ")[-1] for m in caplog.messages if m.startswith(("uploading ", "copying "))]
        assert [Path(u).name for u in uploads if u.endswith(".rpm")] == [pinned.file_name("bc", bc)]
        assert bc.sha256 in _copied(storage, ARCH, tmp_path / "4")
        # the metadata of before the previous update is gone, but not that of the previous one
        assert len([f for f in remote.listing(storage, f"{prefix}/{ARCH}/repodata/") if "primary" in f]) == 2
        # those the storage lost, or changed, which verify tells, and deletes, are copied again
        lost, changed = (
            f"{prefix}/Source/bc-{bc.evr.split(':')[-1]}.src.rpm",
            f"{prefix}/{ARCH}/{pinned.file_name('bc', bc)}",
        )
        assert xcraft("verify", prefix, "--remote", "dev") == (0, "✓ no integrity problems found\n")
        remote.delete(storage, [lost])
        (tmp_path / "changed.rpm").write_bytes(b"changed")
        remote.upload(storage, changed, tmp_path / "changed.rpm")
        code, output = xcraft("verify", prefix, "--remote", "dev", "--fix")
        assert f"✗ {lost.rsplit('/', 1)[0]}: {lost.rsplit('/', 1)[1]}: missing" in output
        assert (
            f"✗ {changed.rsplit('/', 1)[0]}: {changed.rsplit('/', 1)[1]}: not of its SHA-256 {bc.sha256[:12]}" in output
        )
        assert code == 0, output
        assert not remote.exists(storage, changed)
        code, output = xcraft("push", "upstream", "--to", "dev")
        assert code == 0, output
        assert xcraft("verify", prefix, "--remote", "dev") == (0, "✓ no integrity problems found\n")
        # publishing in dev mode copies them from the copy, as they are, while final mode signs them again
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="xcraft"):
            code, output = xcraft("publish", "repos", "--to", "dev", "--stage", f"copy-{STAGE}", "--dev", "copy")
        assert code == 0, output
        copied = [m.split()[1] for m in caplog.messages if m.startswith("copying ")]
        assert f"s3://xcraft-dev/{prefix}/{ARCH}/{pinned.file_name('bc', bc)}" in copied
        assert not [m for m in caplog.messages if m.startswith("uploading ") and "/bc-" in m]
        # one the storage lost is got from its repository instead, by a stage without it
        remote.delete(storage, [f"{prefix}/{ARCH}/{pinned.file_name('bc', bc)}"])
        with _new_store():
            code, output = xcraft("publish", "repos", "--to", "dev", "--stage", f"lost-{STAGE}", "--dev", "copy")
        assert code == 0, output
        # and so is one of other contents under its name, like of an older build, without the SHA-256 of its pin
        work = tmp_path / "5"
        _copied(storage, ARCH, work)
        entries = {repodata.location(e): e for e in (repodata.read(work) or {}).values()}
        repodata.write(work, {f: e for f, e in entries.items() if not f.startswith("bc-")})
        for f in sorted((work / "repodata").iterdir(), key=lambda f: f.name == "repomd.xml"):
            remote.upload(storage, f"{prefix}/{ARCH}/repodata/{f.name}", f)
        (tmp_path / "stale.rpm").write_bytes(b"stale")
        remote.upload(storage, f"{prefix}/{ARCH}/{pinned.file_name('bc', bc)}", tmp_path / "stale.rpm")
        # the main bucket, which the packages are downloaded from, this one
        dev = REMOTE.replace(WEB, WEB.replace("xcraft.web", "xcraft-dev.web"))
        dev = dev.replace('bucket = "xcraft"\n', 'bucket = "xcraft-dev"\n')
        (root / "xcraft.toml").write_text(f'{dev}extra = ["bc"]\n')
        with _new_store():
            code, output = xcraft("publish", "repos", "--to", "dev", "--stage", f"stale-{STAGE}", "--dev", "copy")
        assert code == 0, output
        # a source package forged in the copy, whose metadata isn't signed, isn't in a final snapshot
        forged = next(root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*/SRPMS/*.src.rpm"))
        name = f"bc-{bc.evr.split(':')[-1]}.src.rpm"
        _copied(storage, "Source", work := tmp_path / "6")
        entries = {repodata.location(e): (d, e) for d, e in (repodata.read(work) or {}).items()}
        digest, (primary, filelists, other) = entries[name]
        entry = tuple(text.replace(digest, sha256_of(forged)) for text in (primary, filelists, other))
        repodata.write(work, {name: (entry[0], entry[1], entry[2])})
        for f in sorted((work / "repodata").iterdir(), key=lambda f: f.name == "repomd.xml"):
            remote.upload(storage, f"{prefix}/Source/repodata/{f.name}", f)
        remote.upload(storage, f"{prefix}/Source/{name}", forged)
        code, output = xcraft("publish", "repos", "--to", "dev", "--stage", f"forged-{STAGE}")
        assert code == 0, output
        signer = dev_signer(Project.find())
        manifest = trees.read_manifest(storage, f"repos/9.0/forged-{STAGE}/latest", trusted=signer)
        assert manifest[f"base/Source/{name}"] == digest
    finally:
        clean()


def should_add_the_given_rpms_to_the_upstream_copy(root: Path, tmp_path: Path) -> None:
    (root / "xcraft.toml").write_text(f'{REMOTE}extra = ["bc"]\n')
    storage = Project.find().config.remote["dev"]
    prefix = upstream_copy.PREFIX

    def clean() -> None:  # the copy of the bucket, which the other tests share
        if files := remote.listing(storage, f"{prefix}/"):
            remote.delete(storage, [f"{prefix}/{f}" for f in files])

    clean()
    try:
        assert xcraft("build", "trivial")[0] == 0  # the lock, with bc, and a package of ours
        bc = pinned.pins(project := Project.find())["bc"]
        pinned.download(project, {"bc": bc})
        rpm = pinned.pinned_rpm("bc", bc)
        assert rpm
        # signed with the keys of the repositories only
        ours = next(root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*/RPMS/**/*.rpm"))
        code, output = xcraft("push", "upstream", str(ours))
        assert code == 1
        assert "SIGNATURES NOT OK" in output
        assert not remote.listing(storage, f"{prefix}/")
        code, output = xcraft("push", "upstream", str(rpm))
        assert code == 0, output
        assert "upstream copy: 1 added, 0 there already" in output
        assert _copied(storage, ARCH, tmp_path / "1") == {bc.sha256: pinned.file_name("bc", bc)}
        assert remote.exists(storage, f"{prefix}/{ARCH}/{remote.INDEX}")
        code, output = xcraft("push", "upstream", str(rpm))
        assert code == 0, output
        assert "upstream copy: 0 added, 1 there already" in output
        # one the storage lost is added again
        remote.delete(storage, [lost := f"{prefix}/{ARCH}/{pinned.file_name('bc', bc)}"])
        code, output = xcraft("push", "upstream", str(rpm))
        assert code == 0, output
        assert "upstream copy: 1 added, 0 there already" in output
        assert remote.exists(storage, lost)
        # of the architecture of the copy only
        code, output = xcraft("push", "upstream", str(tmp_path / "bc-1.0-1.s390x.rpm"))
        assert code == 1
        assert f"not of {ARCH}: bc-1.0-1.s390x.rpm" in output
    finally:
        clean()


def should_fetch_the_isos_of_a_publication_but_the_corrupted_ones(root: Path, tmp_path: Path) -> None:
    project = Project.find()
    signer = release_signer(project)
    assert signer
    image = tmp_path / "test.iso"
    image.write_bytes(secrets.token_bytes(2048))
    cached = [cache_image(project, image, signer=signer, netinstall=netinstall) for netinstall in (False, True)]
    assert xcraft("push", "isos")[0] == 0
    for tree in cached:
        shutil.rmtree(tree)
    assert fetch_isos(project, signer=signer)
    assert [tree for tree in cached if not tree.exists()] == []
    # one corrupted: not there, for the publish to get the packages it is made from, but the others
    for tree in cached:
        shutil.rmtree(tree)
    key = iso_key(project, netinstall=True, volid=None, signer=signer)
    storage = project.config.remote["dev"]
    remote.upload(
        storage,
        f"{trees.read_tree(storage, iso_path(project, key), trusted=signer)[0]}/image.iso",
        root / "xcraft.toml",
    )
    assert not fetch_isos(project, signer=signer)
    assert cached[0].exists()
    assert not cached[1].exists()


def should_reject_manifest_paths_out_of_their_tree(root: Path, tmp_path: Path) -> None:
    storage = Project.find().config.remote.get("main")
    assert storage
    signer = release_signer(Project.find())
    assert signer
    key = tmp_path / "key.asc"
    key.write_text(signer.public_key())
    remote.upload(storage, f"{trees.KEYS}/{signer.key}.asc", key)
    payload = tmp_path / "payload"
    # nor be changed by the signature in clear, which drops the spaces ending its lines
    with pytest.raises(ValueError, match="invalid tree path"):
        trees.write_manifest(storage, "trees/bad", {"escaped ": "0" * 64}, signer=signer)
    for name in ("../escaped", "/var/escaped", "a/../../escaped"):
        payload.write_text(f"trees/bad\n{'0' * 64}  {name}\n")
        signer.clearsign(payload, tmp_path / trees.MANIFEST)
        remote.upload(storage, f"trees/bad/{trees.MANIFEST}", tmp_path / trees.MANIFEST)
        assert not trees.download_tree(storage, "trees/bad", tmp_path / "tree")
    assert not list(tmp_path.glob("**/escaped"))


def should_reject_key_files_with_another_key(root: Path, tmp_path: Path) -> None:
    storage = Project.find().config.remote.get("main")
    signer = release_signer(Project.find())
    assert storage
    assert signer
    other = create_dev_key(Project.find(), "intruder")
    key = tmp_path / "key.asc"
    key.write_text(signer.public_key() + other.public_key())
    remote.upload(storage, f"{trees.KEYS}/{signer.key}.asc", key)
    assert trees.public_key(storage, signer.key) is None
    key.write_text(signer.public_key())
    remote.upload(storage, f"{trees.KEYS}/{signer.key}.asc", key)
    trees.forget()
    assert trees.public_key(storage, signer.key) == signer.public_key()


def should_show_the_sizes_of_nested_directories_in_their_pages(root: Path, tmp_path: Path) -> None:
    storage = Project.find().config.remote["main"]
    (tmp_path / "file").write_bytes(b"x" * 1000)
    remote.upload(storage, "nested/a/b/file", tmp_path / "file")
    pages.update_pages(Project.find(), storage, ["nested/a/", "nested/"])
    assert 'href="b/">b/</a></td><td data-k="1000"' in page("nested/a/")
    assert 'href="a/">a/</a></td><td data-k="1000"' in page("nested/")


def should_show_the_logo_of_the_project_in_the_pages(root: Path, tmp_path: Path) -> None:
    storage = Project.find().config.remote["main"]
    (tmp_path / "file").write_bytes(b"x" * 1000)
    remote.upload(storage, "logo/file", tmp_path / "file")
    pages.update_pages(Project.find(), storage, ["logo/"])
    assert "<img" not in page("logo/")
    before, sep, after = (root / "xcraft.toml").read_text().partition("\n[")
    (root / "xcraft.toml").write_text(f'{before}logo = "https://xcp-ng.org/assets/img/mainlogo.png"\n{sep}{after}')
    pages.update_pages(Project.find(), storage, ["logo/"])
    assert '<img src="https://xcp-ng.org/assets/img/mainlogo.png" alt="">' in page("logo/")


def should_read_directory_totals_through_a_proxy(root: Path, tmp_path: Path) -> None:
    """The totals of the pages of the subdirectories are read from their metadata, whose names a proxy may change the
    case of.
    """
    project = Project.find()
    storage = project.config.remote["main"]
    file = tmp_path / "file"
    file.write_bytes(b"x" * 1000)
    prefix = f"cased-{secrets.token_hex(4)}"
    for directory in ("listed", "paged"):
        remote.upload(storage, f"{prefix}/{directory}/file", file)
    pages.update_pages(project, storage, [f"{prefix}/paged/"])

    class Proxy(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # for Expect: 100-continue

        def do_GET(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            headers = {k: v for k, v in self.headers.items() if k.lower() != "expect"}
            with closing(http.client.HTTPConnection("localhost", S3_PORT)) as connection:
                connection.request(self.command, self.path, body, headers=headers)
                response = connection.getresponse()
                data = response.read()
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(key.title(), value)
                self.send_header("Content-Length", response.getheader("Content-Length") or str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        do_HEAD = do_PUT = do_GET  # noqa: N815, as http.server names them

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002, as http.server names it
            pass

    with http.server.ThreadingHTTPServer(("localhost", 0), Proxy) as proxy:
        thread = threading.Thread(target=proxy.serve_forever)
        thread.start()
        try:
            proxied = storage.model_copy(update={"s3_endpoint": f"http://localhost:{proxy.server_port}"})
            pages.update_pages(project, proxied, [f"{prefix}/listed/"])
        finally:
            proxy.shutdown()
            thread.join()
    assert 'href="paged/">paged/</a></td><td data-k="1000"' in page(f"{prefix}/")


def should_list_the_signing_keys_in_a_page(root: Path, tmp_path: Path) -> None:
    project = Project.find()
    storage = project.config.remote["main"]
    signer = release_signer(project)
    assert signer
    file = tmp_path / "file"
    file.write_text("signed tree")
    trees.upload_tree(storage, "pages-with-key", tmp_path, ["file"], signer=signer)
    pages.update_pages(project, storage, ["pages-with-key/"])
    assert f'href="{signer.key}.asc"' in page(".xcraft/keys/")
    internal = page(".xcraft/")
    assert 'href="keys/"' in internal
    assert re.search(r'href="keys/".*?<td data-k="[1-9][0-9]*">', internal)


def should_neither_push_nor_fetch_development_builds(root: Path) -> None:
    commit_base(root, fetched=True)
    git(root, "checkout", "-qb", "feature")
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(f"# {secrets.token_hex(4)}\n{spec.read_text()}")
    assert xcraft("build", "trivial")[0] == 0
    code, output = xcraft("push", "builds", "--to", "main")
    assert code == 0, output
    assert "development builds, not pushed: trivial, with-deps" in output.splitlines()
    assert "0 pushed" in output
    code, output = xcraft("fetch", "builds")
    assert code == 0, output
    assert "development builds, not fetched: trivial, with-deps" in output.splitlines()
    # their final builds, explicitly
    assert xcraft("build", "trivial", "--final")[0] == 0
    code, output = xcraft("push", "builds", "trivial", "--final", "--to", "main")
    assert code == 0, output
    assert "↑ trivial" in output
    # and with the sources, of all the packages
    assert xcraft("build", "--final")[0] == 0
    code, output = xcraft("push", "--final", "--to", "main")
    assert code == 0, output
    assert "↑ with-deps" in output
    shutil.rmtree(root / ".xcraft/cache/builds")
    code, output = xcraft("fetch", "--final")
    assert code == 0, output
    assert "2 fetched, 0 already cached" in output


def should_fetch_the_builds_reused_from_the_main_branch(root: Path) -> None:
    assert xcraft("build")[0] == 0
    commit_base(root, fetched=True)
    assert xcraft("push", "builds", "--to", "main")[0] == 0
    # on a branch, with-deps reuses the build of the main branch, built against the previous trivial
    git(root, "checkout", "-qb", "feature")
    trivial = root / "base/trivial/trivial.spec"
    trivial.write_text(f"# changed\n{trivial.read_text()}")
    assert xcraft("reuse", "with-deps")[0] == 0
    shutil.rmtree(root / ".xcraft/cache/builds")
    code, output = xcraft("build", "with-deps")
    assert code == 0, output
    assert "↓ with-deps fetched" in output
    assert output.splitlines()[-1] == "1 built, 1 fetched"
    # never built again
    shutil.rmtree(root / ".xcraft/cache/builds")
    code, output = xcraft("build", "with-deps", "--fetch=none")
    assert code == 1
    assert f"✗ with-deps: not built for {ARCH}, and the remote storage is not used. It reuses a build of" in output


def should_copy_server_side_only_from_the_storages_of_the_same_s3_service(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Other(http.server.BaseHTTPRequestHandler):
        """Another S3 service, with a bucket of the same name, whose files of the same keys are others: it refuses the
        copies of the ETag of those of the source.
        """

        def do_PUT(self) -> None:
            body = b"<Error><Code>PreconditionFailed</Code><Message>not of this ETag</Message></Error>"
            self.send_response(412)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002, as http.server names it
            pass

    config = Project.find().config
    main, path = config.remote["main"], f"copied-{secrets.token_hex(4)}"
    (tmp_path / "file").write_text("file")
    remote.upload(main, path, tmp_path / "file")
    # the same service, through another endpoint
    dev = config.remote["dev"].model_copy(update={"s3_endpoint": main.s3_endpoint.replace("localhost", "127.0.0.1")})
    remote.transfer(dev, {path: remote.Located(main, path)})
    assert remote.exists(dev, path)
    # with the credentials of the destination only, which reach both buckets
    secret = f"{os.environ['AWS_ACCESS_KEY_ID']}:{os.environ['AWS_SECRET_ACCESS_KEY']}"
    with monkeypatch.context() as patch:
        patch.delenv("AWS_ACCESS_KEY_ID")
        patch.delenv("AWS_SECRET_ACCESS_KEY")
        patch.setattr(keyring, "get_password", lambda _, name: secret if name == dev.credentials_name else None)
        remote.transfer(dev, {f"{path}-again": remote.Located(main, path)})
    assert remote.exists(dev, f"{path}-again")
    with http.server.ThreadingHTTPServer(("localhost", 0), Other) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        other = dev.model_copy(update={"s3_endpoint": f"http://localhost:{server.server_port}"})
        try:
            with pytest.raises(remote.RemoteError, match="doesn't match at"):
                remote.transfer(other, {f"{path}-{n}": remote.Located(main, path) for n in range(2)})
        finally:
            server.shutdown()
