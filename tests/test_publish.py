"""Publishing snapshots of the repositories and ISOs to the remote storage, and what is made from them: their
retention, metalinks, mirrors, and the maintenance branches.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.request
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import cast
from urllib.parse import quote

import pytest

from tests import (
    ARCH,
    PLATFORM,
    REMOTE,
    S3_PORT,
    STAGE,
    TOYS,
    WEB,
    WEB_PORT,
    cache_image,
    commit_base,
    edit,
    garage,
    git,
    locked,
    needs_gpg,
    page,
    pushed_iso,
    unsigned,
    update,
    write_spec,
    xcraft,
)  # fmt: skip
from xcraft.buildenv import repodata, upstream_copy
from xcraft.buildenv.buildlock import load_builds, save_builds
from xcraft.buildenv.lock import Pin, load_lock
from xcraft.buildenv.resolution import resolve_image
from xcraft.buildenv.rpmsign import check_signatures
from xcraft.builds import buildid, scheduler
from xcraft.builds.cache import BuildError, build_path, cache_keys, signed_build_dir, write_build_manifest
from xcraft.commands.publish import _check_promoted_builds
from xcraft.distribution import metalink, mirror, prune, released, upload, upstream_signed
from xcraft.distribution import publish as publisher
from xcraft.distribution.iso import (
    REPOSITORY,
    SIGNATURE,
    IsoRequest,
    checkout_iso,
    iso_inputs,
    iso_key,
    iso_name,
    iso_path,
    push_isos,
    pushed_isos,
    pushed_snapshot_isos,
    snapshot_isos,
)
from xcraft.process import sha256_of
from xcraft.project import Project, Remote, Retention
from xcraft.signing import (
    KEY_FILE,
    Signer,
    create_dev_key,
    dev_signer,
    key_signer,
    release_signer,
    signed_by,
    signer_key_file,
)
from xcraft.storage import pages, remote, trees

ARCHES = {"x86_64_v2": {PLATFORM: ARCH, "linux/amd64": "x86_64"}}.get(ARCH, {PLATFORM: ARCH})
"""The architectures the host runs, by platform, all built for: two on x86_64."""


@pytest.fixture
def root(storage_root: Path) -> Path:
    return storage_root


def should_copy_pushed_isos_to_snapshots_rather_than_upload_them(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    project = Project.find()
    signer, image, cached = pushed_iso(project, tmp_path)
    assert "0 ISOs pushed, 1 already" in xcraft("push", "isos")[1]
    storage = project.config.remote["dev"]
    # nor is one the storage lost taken for there
    directory, _ = trees.read_tree(storage, iso_path(project, cached.name), trusted=signer)
    remote.delete(storage, [f"{directory}/image.iso"])
    # nor one whose detached signature is damaged in the cache: to make again, nor taken from there
    signature = (cached / SIGNATURE).read_bytes()
    (cached / SIGNATURE).write_text("damaged")
    code, output = xcraft("push", "isos")
    assert code == 1
    assert "has no valid signature by" in " ".join(output.split())
    with pytest.raises(RuntimeError, match="has no valid signature by"):
        checkout_iso(project, IsoRequest(signer=signer))

    (cached / SIGNATURE).write_bytes(signature)
    assert "1 ISOs pushed, 0 already" in xcraft("push", "isos")[1]
    assert remote.exists(storage, f"{directory}/image.iso")
    snapshot = tmp_path / "snapshot"
    published = snapshot / "iso" / iso_name(project, netinstall=False, signer=signer)
    published.parent.mkdir(parents=True)
    shutil.copy2(image, published)
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        stored = push_isos(project, storage, signer=signer)
        upload.Uploader(project, storage, signer, build=False).upload_isos(
            snapshot, "cache-reuse", iso_inputs(project, signer=signer), stored=stored
        )()
    assert any(m.startswith("copying ") and "/image.iso to " in m for m in caplog.messages)
    assert not any(m.startswith(f"uploading {published} ") for m in caplog.messages)
    assert not any(m.startswith("downloading ") and f"/{published.name} to " in m for m in caplog.messages)
    # with the checksums of the ISOs of all the architectures, signed
    manifest = trees.read_manifest(storage, f"isos/9.0/{STAGE}/cache-reuse", trusted=signer)
    assert {published.name, upload.SUMS, f"{upload.SUMS}.asc"} <= manifest.keys()
    sums = tmp_path / upload.SUMS
    assert remote.download(storage, f"isos/9.0/{STAGE}/cache-reuse/{upload.SUMS}", sums)
    assert sums.read_text() == f"{sha256_of(image)}  {published.name}\n"


def should_publish_dated_and_latest_snapshots_of_all_architectures(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arches = list(ARCHES.values())
    platforms = ", ".join(f'"{p}"' for p in ARCHES)
    (root / "xcraft.toml").write_text(
        REMOTE.replace(f'["{PLATFORM}"]', f"[{platforms}]") + 'extra = ["bc"]\nname = "distro"\n'
    )
    code, output = xcraft("publish", "--to", "main")
    assert code == 0, output
    assert {"bc", "glibc"} <= set(load_lock(Project.find()).runtime[ARCH])
    bc = resolve_image(Project.find()).packages["bc"]
    assert bc.repo == "baseos"
    storage = Project.find().config.remote.get("main")
    assert storage
    day = output.split(f"published repos/9.0/{STAGE}/")[1].split(",")[0]  # of the publish, which may be yesterday
    for name in (day, "latest"):
        base = f"repos/9.0/{STAGE}/{name}/base"
        for repo in (*arches, "Source"):
            assert remote.exists(storage, f"{base}/{repo}/repodata/repomd.xml")
            assert remote.exists(
                storage, f"{base}/{repo}/trivial-1.0-1+b1.xcpng8.99.{'src' if repo == 'Source' else 'noarch'}.rpm"
            )
        # the sources of the upstream packages too
        assert remote.exists(storage, f"{base}/Source/bc-{bc.evr}.src.rpm")
        assert 'href="trivial-1.0-1%2Bb1.xcpng8.99.noarch.rpm"' in page(f"{base}/{arches[-1]}/")
        # the .repo files named after the distribution, each of its own repository: the latest one follows the stage
        tree = f"{storage.url.rstrip('/')}/repos/9.0/{STAGE}/{name}"
        for arch in arches:
            assert remote.download(storage, f"repos/9.0/{STAGE}/{name}/distro-{STAGE}-{arch}.repo", root / "x.repo")
            repo = (root / "x.repo").read_text()
            assert repo.startswith(f"[distro-{STAGE}-{name}]\n"), repo
            assert f"baseurl={tree}/base/{arch}/\n" in repo
            assert f"gpgkey={tree}/RPM-GPG-KEY" in repo
    # a second one the same day, without changing the locks, of the repositories only, like all without [iso], of
    # another with-deps: the source package of trivial, copied from the latest snapshot, is the one of its metadata
    spec = root / "base/with-deps/with-deps.spec"
    spec.write_text(spec.read_text().replace('echo "with-deps"', 'echo "with-deps, changed"'))
    assert xcraft("build", "--ids")[0] == 0
    code, output = xcraft("publish", "repos", "--to", "main", "--locked")
    assert code == 0, output
    assert f"published repos/9.0/{STAGE}/{day}.2, and as repos/9.0/{STAGE}/latest" in output
    assert trees.download_tree(storage, f"repos/9.0/{STAGE}/latest", tmp_path / "latest")
    sources = tmp_path / "latest/base/Source"
    srpms = {sha256_of(srpm) for srpm in sources.glob("*.src.rpm")}
    assert srpms
    assert srpms <= (repodata.read(sources) or {}).keys()
    assert not trees.tree_exists(storage, f"isos/9.0/{STAGE}/latest")
    # An explicit stage has an independent snapshot sequence and latest tree.
    incoming = f"{STAGE}-incoming"
    code, output = xcraft("publish", "--to", "main", "--stage", incoming, "repos", "--locked")
    assert code == 0, output
    assert f"published repos/9.0/{incoming}/{day}, and as repos/9.0/{incoming}/latest" in output
    assert trees.tree_exists(storage, f"repos/9.0/{STAGE}/latest")
    assert trees.tree_exists(storage, f"repos/9.0/{incoming}/latest")
    code, output = xcraft("publish", "isos", "--to", "main")
    assert code == 2
    assert "no ISO to publish: see [iso] in xcraft.toml" in output
    # a local one is of the host's architecture, unless asked; signed again, from the originals of the pinned packages
    code, output = xcraft("publish", "--local")
    assert code == 0, output
    # with the source packages their headers say, rather than those of the repositories, which may have dropped them

    def dropped(project: Project, names: list[str]) -> dict[str, str]:
        if names:
            msg = f"no source package for: {', '.join(names)}"
            raise BuildError(msg)
        return {}

    with monkeypatch.context() as patch:
        patch.setattr("xcraft.distribution.publish._srpm_names", dropped)
        code, output = xcraft("publish", "repos", "--local")
    assert code == 0, output
    assert sorted(p.name for p in (root / ".xcraft/publish/base").iterdir()) == ["Source", ARCH]
    if len(arches) > 1:
        assert f"warning: only {ARCH} is published, not x86_64: --arch all publishes them all" in output
        code, output = xcraft("publish", "--local", "--arch", "x86_64")
        assert code == 0, output
        assert "warning" not in output
        assert sorted(p.name for p in (root / ".xcraft/publish/base").iterdir()) == ["Source", "x86_64"]


def should_publish_only_what_the_storage_has_with_fetch_only(root: Path) -> None:
    (root / "xcraft.toml").write_text(REMOTE)
    # nothing built yet: it fails, rather than building
    code, output = xcraft("publish", "repos", "--to", "main", "--fetch-only")
    assert code != 0
    assert f"not built for {ARCH}: trivial" in output
    assert not list((root / ".xcraft/cache/builds").glob(f"*/{ARCH}/trivial/*"))
    code, output = xcraft("publish", "repos", "--to", "main")
    assert code == 0, output
    # promoted to another stage from the builds of the storage alone, without the local ones
    shutil.rmtree(root / ".xcraft/cache/builds")
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", f"{STAGE}-ci", "--fetch-only", "--locked")
    assert code == 0, output
    assert f"published repos/9.0/{STAGE}-ci/" in output
    assert "trivial built" not in output


def should_publish_nothing_when_the_builds_find_dependencies_with_locked(root: Path) -> None:
    (root / "xcraft.toml").write_text(REMOTE)
    # trivial declares bash, which the published repositories keep, and with-deps, which nothing is built against, has
    # a script of bash: what rpm generated for it requires bash too
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch", "BuildArch: noarch\nRequires: bash"))
    spec = root / "base/with-deps/with-deps.spec"
    plain = spec.read_text()
    spec.write_text(
        plain.replace('echo "with-deps" > with-deps.txt', 'printf "#!/bin/bash\\necho\\n" > with-deps.txt').replace(
            "cp %{name}-%{version}/with-deps.txt", "install -m 755 %{name}-%{version}/with-deps.txt"
        )
    )
    assert xcraft("build", "--ids")[0] == 0
    code, output = xcraft("publish", "repos", "--to", "main")
    assert code == 0, output
    # without the script: what its build finds changes, but neither the upstream packages published nor the build IDs
    spec.write_text(plain)
    assert xcraft("build", "--ids")[0] == 0
    code, output = xcraft("publish", "repos", "--to", "main", "--locked")
    assert code == 1, output
    assert "  The generated requirements of with-deps resolve to:\n    no longer: bash\n" in output
    assert "published" not in output


def should_publish_releases_with_the_builds_of_main_signed_again_by_the_release_key(root: Path) -> None:
    # any remote of xcraft.toml, by its name, like a bucket of the releases of a major version
    garage("bucket", "create", bucket := f"xcraft-release-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    garage("bucket", "website", "--allow", bucket)
    code, output = xcraft("publish", "repos", "--to", "main")
    assert code == 0, output
    project = Project.find()
    main = project.config.remote["main"]
    release = create_dev_key(project, "Release <release@example.com>")
    try:
        (root / "xcraft.toml").write_text(
            f'{REMOTE}[remote.release-9]\nurl = "http://{bucket}.web.garage.localhost:{WEB_PORT}"\n'
            f's3_endpoint = "http://localhost:{S3_PORT}"\nbucket = "{bucket}"\ntrusted_keys = ["{release.key}"]\n'
        )
        # from the builds of the main bucket alone, without building, as tested there: not from another local build of
        # the same key, signed, here the packages of with-deps as those of trivial
        signer = release_signer(project)
        assert signer
        keys = cache_keys(project, ids=buildid.read(project))
        local = signed_build_dir(project, signer.key, "trivial", keys["trivial"])
        (rpm,) = local.glob("RPMS/*/trivial-*.rpm")
        (other,) = signed_build_dir(project, signer.key, "with-deps", keys["with-deps"]).glob("RPMS/*/*.rpm")
        shutil.copyfile(other, rpm)
        write_build_manifest(project, "trivial", keys["trivial"], local, signer)
        tested_root, tested = trees.read_tree(main, build_path(project, "trivial", keys["trivial"], signer.key))
        tested_rpm = next(f for f in tested if f.endswith(rpm.name))
        assert remote.download(main, f"{tested_root}/{tested_rpm}", root / "tested.rpm")
        stage = f"{STAGE}-release"
        code, output = xcraft("publish", "repos", "--to", "nope", "--dev-key", "--stage", stage)
        assert code == 2
        assert "no nope remote storage: see [remote.nope] in xcraft.toml" in " ".join(output.replace("│", "").split())
        code, output = xcraft(
            "publish", "repos", "--to", "release-9", "--dev-key", "--stage", stage, "--fetch-only", "--locked"
        )
        assert code == 0, output
        storage = Project.find().config.remote["release-9"]
        assert trees.tree_exists(storage, f"repos/9.0/{stage}/latest", trusted=release)
        promoted = next(f for f in trees.read_manifest(storage, f"repos/9.0/{stage}/latest") if f.endswith(rpm.name))
        assert remote.download(storage, f"repos/9.0/{stage}/latest/{promoted}", root / "promoted.rpm")

        def header(path: Path) -> str:  # which signing again keeps
            return subprocess.run(
                ["rpm", "-qp", "--qf", "%{SHA256HEADER}", str(path)], check=True, capture_output=True, text=True
            ).stdout

        assert header(root / "promoted.rpm") == header(root / "tested.rpm") != header(rpm)
        # the release bucket has the builds and the upstream packages signed by the release key only
        assert {f.split("/")[0] for f in remote.listing(storage, ".xcraft/builds/")} == {release.key}
        assert {f.split("/")[0] for f in remote.listing(storage, ".xcraft/upstream-signed/")} <= {release.key}
        assert not remote.listing(storage, ".xcraft/upstream/")
        # and the main bucket nothing of it
        assert not remote.listing(main, f".xcraft/builds/{release.key}/")
        # published again from the builds it signed, once the main bucket pruned them
        builds = f"{build_path(project, 'trivial', keys['trivial'], signer.key)}/"
        remote.delete(main, [builds + f for f in remote.listing(main, builds)])
        trees.forget()
        code, output = xcraft(
            "publish", "repos", "--to", "release-9", "--dev-key", "--stage", f"{stage}-2", "--fetch-only", "--locked"
        )
        assert code == 0, output
    finally:
        subprocess.run(["gpgconf", "--homedir", str(release.gnupghome), "--kill", "gpg-agent"], check=False)


def should_lock_what_is_published_when_preparing(root: Path) -> None:
    # what our packages need at runtime, like the build roots
    (root / "xcraft.toml").write_text(f'{REMOTE}extra = ["bc"]\n')
    assert xcraft("build", "--ids")[0] == 0
    buildid.update(Project.find())  # and the build IDs
    (root / "xcraft.toml").write_text(REMOTE)
    # the options of publish apply to its subcommands too, given before them
    for args in (["publish", "--locked", "--local"], ["publish", "--locked", "--local", "repos"],
                 ["publish", "--locked", "repos", "--local"], ["build", "--locked", "--dry-run"]):  # fmt: skip
        code, output = xcraft(*args)
        assert code == 1
        assert re.search(rf"--locked forbids it: .*-runtime\.{ARCH} bc\b", output)


def should_refuse_upstream_packages_not_signed_by_their_repositories(root: Path) -> None:
    (root / "xcraft.toml").write_text(f'{REMOTE}extra = ["bc"]\n')
    assert xcraft("build", "trivial")[0] == 0
    bc = resolve_image(Project.find()).packages["bc"]
    srpm = root / f".xcraft/cache/srpms/bc-{bc.evr}.src.rpm"
    srpm.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(next(root.glob(f".xcraft/cache/builds/*/{ARCH}/trivial/*/SRPMS/*.src.rpm")), srpm)
    code, output = xcraft("publish", "--local")
    assert code == 1
    assert f"✗ base/Source/{srpm.name}: digests SIGNATURES NOT OK" in output
    assert "some upstream packages are not signed with the keys of the repositories" in output


@needs_gpg
def should_sign_published_packages_and_metadata(root: Path) -> None:
    toml = unsigned(REMOTE)
    (root / "xcraft.toml").write_text(toml)
    code, output = xcraft("publish", "--to", "main")
    assert code == 2
    assert "no key to sign the packages" in " ".join(output.replace("│", "").split())
    # not the name of the key of another test, which checks that the main bucket has none of its builds
    signer = create_dev_key(Project.find(), "Signer <signer@example.com>")
    try:
        # the developer's key, without a release one
        code, output = xcraft("publish", "--local")
        assert code == 0, output
        assert (root / ".xcraft/publish/RPM-GPG-KEY").read_text() == signer.public_key()
        # Its remote builds and snapshots are trusted without adding the developer key to the config.
        code, output = xcraft("push", "builds", "--to", "main")
        assert code == 0, output
        shutil.rmtree(root / ".xcraft/cache/builds")
        code, output = xcraft("fetch", "builds")
        assert code == 0, output
        assert "fetched" in output
        code, output = xcraft("publish", "--to", "main")
        assert code == 0, output
        storage = Project.find().config.remote.get("main")
        assert storage
        assert trees.tree_exists(storage, f"repos/9.0/{STAGE}/latest", trusted=signer)
        assert not trees.tree_exists(storage, f"repos/9.0/{STAGE}/latest")
        # again, on that latest snapshot, which the configuration does not trust
        assert xcraft("publish", "--to", "main")[0] == 0
        (root / "xcraft.toml").write_text(
            re.sub(r"trusted_keys = \[.*?\]", f'trusted_keys = ["{signer.key}"]', toml)
            + f'[sign]\nkey = "{signer.key}"\ngnupghome = "{signer.gnupghome}"\n'
        )
        code, output = xcraft("publish", "--to", "main")
        assert code == 0, output
        snapshot = root / ".xcraft/publish"
        assert (snapshot / "RPM-GPG-KEY").read_text() == signer.public_key()
        for repo in (ARCH, "Source"):
            assert (snapshot / "base" / repo / "repodata/repomd.xml.asc").exists()
        ours = [f"base/{ARCH}/trivial-1.0-1+b1.xcpng8.99.noarch.rpm", "base/Source/trivial-1.0-1+b1.xcpng8.99.src.rpm"]
        storage = Project.find().config.remote.get("main")
        assert storage
        # copied from its signed build in the storage, listed with the metadata of the build
        for rpm in ours:
            assert not (snapshot / rpm).exists()
            assert remote.download(storage, f"repos/9.0/{STAGE}/latest/{rpm}", snapshot / rpm)
        check_signatures(Project.find(), snapshot, ours, what="packages of ours", public_key=signer.public_key())
        assert remote.exists(storage, f"repos/9.0/{STAGE}/latest/base/{ARCH}/repodata/repomd.xml.asc")
        signed = list((root / ".xcraft/cache/builds" / signer.key / ARCH / "trivial").iterdir())
        assert trees.tree_exists(storage, f".xcraft/builds/{signer.key}/{ARCH}/trivial/{signed[0].name}")
        # signed once: the next snapshots have the same files
        rpm = signed[0] / "RPMS/noarch/trivial-1.0-1+b1.xcpng8.99.noarch.rpm"
        before = rpm.read_bytes()
        assert xcraft("publish", "--to", "main")[0] == 0
        assert rpm.read_bytes() == before
        config = root / "xcraft.toml"
        config.write_text(config.read_text().replace(f'key = "{signer.key}"', f'key = "{"0" * 40}"'))
        code, output = xcraft("publish", "--key", signer.key, "--to", "main", "repos", "--locked")
        assert code == 0, output
        # Developer publishing defaults to the independent dev bucket and ignores the configured release key.
        code, output = xcraft("publish", "repos", "--locked")
        assert code == 0, output
        dev_storage = Project.find().config.remote["dev"]
        assert trees.tree_exists(dev_storage, f"repos/9.0/{STAGE}/latest", trusted=signer)
        assert not trees.tree_exists(dev_storage, f"repos/9.0/{STAGE}/latest")
        assert trees.tree_exists(
            dev_storage, f".xcraft/builds/{signer.key}/{ARCH}/trivial/{signed[0].name}", trusted=signer
        )
    finally:
        subprocess.run(["gpgconf", "--homedir", str(signer.gnupghome), "--kill", "gpg-agent"], check=False)


def should_keep_the_published_history_of_a_stage_through_interrupted_publications(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / ".gitignore").write_text(".xcraft/\n")
    assert xcraft("publish", "repos", "--to", "main")[0] == 0  # out of git, locking the platforms of the test
    commit_base(root, fetched=True)
    project = Project.find()

    def recorded() -> str:
        return released.released_commit(Project.find(), "main", "9.0", STAGE)

    # the same builds, from a later commit: republished, with its commit
    git(root, "commit", "-q", "--allow-empty", "-m", "later")
    later = git(root, "rev-parse", "HEAD")
    code, output = xcraft("publish", "repos", "--to", "main")
    assert code == 0, output
    assert "republished the matching snapshot" in output
    assert recorded() == later
    # from a commit dropping it: refused, but once the fixes it omits are reviewed, and acknowledged
    git(root, "checkout", "-q", "-b", "other", "HEAD^")
    edit(root, "other")
    assert xcraft("build")[0] == 0  # which records what the builds find
    git(root, "commit", "-qam", "other")
    code, output = xcraft("publish", "repos", "--to", "main")
    assert code == 1
    assert f"is of {later[:12]}, which the checkout doesn't descend from" in " ".join(output.split())
    assert f"--diverge-from {later}" in " ".join(output.split())
    code, output = xcraft("publish", "repos", "--to", "main", "--diverge-from", later)
    assert code == 0, output
    other = git(root, "rev-parse", "HEAD")
    assert recorded() == other
    # interrupted once hosts may have a part of it: its commit is the published one, which the next publications keep
    git(root, "checkout", "-q", "master")
    edit(root, "fix")
    assert xcraft("build")[0] == 0  # which records what the builds find
    git(root, "commit", "-qam", "fix")
    fix = git(root, "rev-parse", "HEAD")
    latest = f"repos/9.0/{STAGE}/latest"
    transfer = remote.transfer

    def interrupted(
        storage: Remote,
        files: Mapping[str, str | Path | remote.Located],
        on_line: Callable[[str], None] = lambda _: None,
        *,
        requests: int | None = None,
        moved: Callable[[int], None] | None = None,
    ) -> None:
        if any(f.startswith(f"{latest}/") for f in files):
            msg = "interrupted"
            raise remote.RemoteError(msg)
        transfer(storage, files, on_line, requests=requests, moved=moved)

    with monkeypatch.context() as patch:
        patch.setattr(remote, "transfer", interrupted)
        code, output = xcraft("publish", "repos", "--to", "main", "--diverge-from", other)
    assert code == 1
    assert not trees.read_manifest(project.config.remote["main"], latest)
    with pytest.raises(released.ReleaseError, match=f"the publication of {latest}, from {fix[:12]}, was interrupted"):
        recorded()
    git(root, "checkout", "-q", "other")
    code, output = xcraft("publish", "repos", "--to", "main", "--diverge-from", fix)
    assert code == 1
    interrupting = f"the publication of {latest} from {fix} was interrupted, and hosts may have a part of it"
    assert f"{interrupting}: publish that commit again first" in " ".join(output.split())
    # published again, which completes it
    git(root, "checkout", "-q", "master")
    code, output = xcraft("publish", "repos", "--to", "main")
    assert code == 0, output
    assert recorded() == fix
    # a commit recorded as a ref, which moves, or not fetched, can't be verified, even acknowledged
    storage, signer = project.config.remote["main"], release_signer(project)
    assert signer
    for commit, error in (
        ("master", "which isn't a full commit ID"),
        ("1" * 40, "which isn't a commit of the checkout"),
    ):
        with project.tmp_dir("inputs") as work:
            assert trees.download_tree(storage, upload.inputs_tree(latest), work)
            inputs = upload.SnapshotInputs.model_validate_json((work / upload.INPUTS).read_bytes())
            (work / upload.INPUTS).write_text(inputs.model_copy(update={"commit": commit}).model_dump_json())
            trees.upload_tree(storage, upload.inputs_tree(latest), work, [upload.INPUTS], signer=signer)
        trees.forget()
        code, output = xcraft("publish", "repos", "--to", "main", "--diverge-from", commit)
        assert code == 1
        assert error in " ".join(output.split())


def should_promote_the_recorded_builds_of_a_commit_even_once_its_branch_is_deleted(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / ".gitignore").write_text(".xcraft/\n")
    commit_base(root, fetched=True)
    code, output = xcraft("branch", "maint", "9.0", "--at", git(root, "rev-parse", "HEAD"))
    assert code == 0, output
    git(root, "checkout", "-q", "maint/9.0")
    edit(root, "fix", top=False)
    assert xcraft("build", "--ids")[0] == 0
    git(root, "commit", "-qam", "fix")
    fix = git(root, "rev-parse", "HEAD")
    assert xcraft("publish", "repos", "--to", "main")[0] == 0
    # selected for another stage by its stage branch, without the maintenance branch, nor the builds made
    git(root, "checkout", "-q", "--detach")
    git(root, "branch", "-q", "-D", "maint/9.0")
    shutil.rmtree(root / ".xcraft/cache/builds")
    stage = f"{STAGE}-ci"
    for name, value in (("GITHUB_REF_TYPE", "branch"), ("GITHUB_REF_NAME", f"stage/9.0/{stage}")):
        monkeypatch.setenv(name, value)
    # of the stage of the branch, by a promotion only
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", STAGE, "--locked", "--fetch-only")
    assert code == 2
    assert f"promotes to the stage {stage} of the release 9.0, but this publishes to {STAGE}" in " ".join(
        output.replace("│", "").split()
    )
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked")
    assert code == 2
    assert "which is published with --locked --fetch-only" in " ".join(output.replace("│", "").split())
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked", "--fetch-only")
    assert code == 0, output
    assert "built" not in output
    assert released.released_commit(Project.find(), "main", "9.0", stage) == fix
    project = Project.find()
    storage = project.config.remote["main"]
    assert "trivial-1.0-1+b1.1.xcpng8.99.noarch.rpm" in " ".join(
        trees.read_manifest(storage, f"repos/9.0/{stage}/latest")
    )
    # of the commit pushed only
    monkeypatch.setenv("GITHUB_SHA", "1" * 40)
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked", "--fetch-only")
    assert code == 2
    assert f"promotes {'1' * 12}, the commit pushed, but the checkout is {fix[:12]}" in " ".join(
        output.replace("│", "").split()
    )
    monkeypatch.delenv("GITHUB_SHA")
    # of the signed builds of the storage, which the local ones fetched don't stand for, even republished
    signer = release_signer(project)
    assert signer
    build = build_path(project, "trivial", cache_keys(project, ids=buildid.read(project))["trivial"], signer.key)
    remote.delete(storage, [f"{build}/{trees.MANIFEST}"])
    trees.forget()
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked", "--fetch-only")
    assert code == 1
    assert f"has no build of trivial +b1.1 on {ARCH} signed by a key it trusts" in " ".join(output.split())
    # its build IDs as recorded, of its sources, from a commit
    builds = root / "xcraft.builds"
    builds.write_text(builds.read_text().replace(buildid.read(Project.find())["trivial"].key, "0" * 64))
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked", "--fetch-only")
    assert code == 2
    assert "a promotion publishes a commit as it is, but the checkout has changes" in " ".join(
        output.replace("│", "").split()
    )
    git(root, "commit", "-qam", "renumbered")
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked", "--fetch-only")
    assert code == 1
    assert "trivial +b1.1 is the build of other sources, or other dependencies" in " ".join(output.split())


def _stable(root: Path) -> tuple[str, tuple[str, ...]]:
    """Make a stage of the test the stable one, and return it, with the arguments promoting a commit to it."""
    (root / ".gitignore").write_text(".xcraft/\n")
    stable, config = f"{STAGE}-stable", root / "xcraft.toml"
    config.write_text(
        config.read_text()
        + f'\n[publish.stable]\nstage = "{stable}"\n\n[publish.stages.{stable}]\nwithdrawals = false\n'
    )
    return stable, ("publish", "repos", "--to", "main", "--locked", "--fetch-only", "--stage", stable)


def should_publish_to_the_stable_stage_only_the_promotions_of_commits(root: Path) -> None:
    stable, promote = _stable(root)
    assert xcraft("publish", "repos", "--to", "main")[0] == 0  # the builds, to another stage, out of git
    # out of git, by a development publication, from a checkout with changes: never
    for args, checkout in (
        (promote, "out of git"),
        (promote[:-3] + promote[-2:], "unpromoted"),
        ((*promote, "--dev", "pr5", "--withdraw"), "of a development"),
        (promote, "with changes"),
    ):
        if checkout == "unpromoted":
            commit_base(root, fetched=True)
        if checkout == "with changes":
            edit(root, "changed")
        code, output = xcraft(*args)
        assert code == 2, (checkout, output)
        assert "stable stage, which only the promotion of a commit publishes" in " ".join(
            output.replace("│", "").split()
        ) or "the checkout has changes" in " ".join(output.replace("│", "").split()), (checkout, output)
    git(root, "checkout", "-q", ".")
    project = Project.find()
    storage = project.config.remote["main"]
    assert not trees.read_manifest(storage, f"repos/9.0/{stable}/latest")
    # a commit, first, never withdrawing packages
    base = git(root, "rev-parse", "HEAD")
    assert xcraft(*promote)[0] == 0
    code, output = xcraft(*promote, "--withdraw")
    assert code == 2
    assert f"--withdraw can't publish to {stable}, the stable stage" in " ".join(output.replace("│", "").split())
    # a fix, whose numbers the next publications keep, even acknowledging a divergence
    edit(root, "fix")
    assert xcraft("build")[0] == 0  # which records what the builds find
    git(root, "commit", "-qam", "fix")
    fix = git(root, "rev-parse", "HEAD")
    assert xcraft("publish", "repos", "--to", "main")[0] == 0
    assert xcraft(*promote)[0] == 0
    assert released.released_commit(Project.find(), "main", "9.0", stable) == fix
    git(root, "checkout", "-q", "-b", "older", base)
    code, output = xcraft(*promote, "--diverge-from", fix)
    assert code == 1
    assert f"lose or lower numbers {fix[:12]} published on the stable stage" in " ".join(output.split())
    assert "trivial 1.0-1 +b2 (+b1)." in " ".join(output.split())
    # but the same builds, signed by another key: of the same headers
    git(root, "checkout", "-q", "master")
    other = create_dev_key(project, "Other")
    config = root / "xcraft.toml"
    config.write_text(config.read_text().replace('trusted_keys = ["', f'trusted_keys = ["{other.key}", "'))
    git(root, "commit", "-qam", "trust another key")
    code, output = xcraft(*promote, "--dev-key")
    assert code == 0, output
    assert "republished" not in output
    # nor removed as a whole
    published = remote.listing(storage, f"repos/9.0/{stable}/")
    code, output = xcraft("unpublish", "--to", "main", "--stage", stable)
    assert code == 2, output
    assert f"{stable} is the stable stage of main" in " ".join(output.replace("│", "").split())
    assert xcraft("unpublish", "--to", "main", "--stage", stable, "--snapshot", "2026-12-26")[0] == 2
    assert remote.listing(storage, f"repos/9.0/{stable}/") == published


def should_keep_the_numbers_of_the_stable_repositories_when_publishing_only_isos(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_base(root, fetched=True)
    base = git(root, "rev-parse", "HEAD")
    git(root, "commit", "-q", "--allow-empty", "-m", "side")
    side = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "--detach", base)
    project = Project.find()
    uploader = upload.Uploader(project, project.config.remote["main"], Signer("A" * 40), build=False)
    commits, checked = {"repos": side, "isos": base}, []

    def read(latest: str) -> tuple[released.SnapshotInputs, dict[str, str]]:
        return released.SnapshotInputs(keys={}, files={}, commit=commits[latest.split("/", maxsplit=1)[0]]), {}

    monkeypatch.setattr(uploader, "_read_latest", read)
    monkeypatch.setattr(remote, "listing", lambda *_: {"file": 1})
    monkeypatch.setattr(buildid, "check_published_numbers", lambda _, commit: checked.append(commit))
    # the ancestry is that of the ISOs published, the numbers those of the repositories, even divergent
    uploader.check_history(["isos"], [], stable=True)
    uploader.check_history(["repos", "isos"], [side], stable=True)
    assert checked == [side, side]
    with pytest.raises(BuildError, match="which the checkout doesn't descend from"):
        uploader.check_history(["repos"], [], stable=True)
    for commit, error in ((f"{base}-dirty", f"records {base}-dirty, so"), (None, "records no commit, so")):
        monkeypatch.setitem(commits, "repos", commit)
        uploader.check_history(["repos"], [])
        with pytest.raises(BuildError, match=error):
            uploader.check_history(["isos"], [], stable=True)
    assert checked == [side, side]
    monkeypatch.setattr(remote, "listing", lambda *_: {})
    uploader.check_history(["isos"], [], stable=True)  # the first publication of the repositories


def should_keep_the_stable_stage_from_downgrades_and_complete_its_interrupted_publications(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stable, promote = _stable(root)
    testing = (*promote[:-1], f"{STAGE}-testing")
    spec = root / "base/trivial/trivial.spec"
    one = spec.read_text()
    spec.write_text(one.replace("Version: 1.0", "Version: 2.0"))
    assert xcraft("publish", "repos", "--to", "main")[0] == 0
    commit_base(root, fetched=True)
    two = git(root, "rev-parse", "HEAD")
    storage, latest = Project.find().config.remote["main"], f"repos/9.0/{stable}/latest"
    transfer = remote.transfer

    def interrupted(
        storage: Remote, files: Mapping[str, str | Path | remote.Located], *args: object, **kwargs: object
    ) -> None:
        transfer(storage, files, *args, **kwargs)  # ty: ignore[invalid-argument-type]
        if any(f.startswith(f"{latest}/") for f in files):
            msg = "interrupted"
            raise remote.RemoteError(msg)

    # the first publication too, completed once interrupted
    with monkeypatch.context() as patch:
        patch.setattr(remote, "transfer", interrupted)
        assert xcraft(*promote)[0] == 1
    code, output = xcraft(*promote)
    assert code == 0, output
    assert xcraft(*testing)[0] == 0
    # reverted: a testing stage takes the lower version
    spec.write_text(one)
    assert xcraft("publish", "repos", "--to", "main")[0] == 0
    git(root, "commit", "-qam", "back to 1.0")
    assert xcraft(*testing)[0] == 0
    # never the stable one, even when the storage lost the higher one, which hosts may have
    (higher,) = [f for f in trees.read_manifest(storage, latest) if f.startswith(f"base/{ARCH}/trivial-2.0-")]
    for lost in (False, True):
        if lost:
            remote.delete(storage, [f"{latest}/{higher}"])
            trees.forget()
        code, output = xcraft(*promote)
        assert code == 1
        assert "it has lower versions than trivial-2.0-1+b1.xcpng8.99.noarch" in " ".join(output.split()), output
    assert released.released_commit(Project.find(), "main", "9.0", stable) == two
    # interrupted once it changed the latest snapshot: completed by its commit only, checked against what it replaces
    git(root, "checkout", "-q", "-b", "upgrade", two)
    edit(root, "upgrade")
    assert xcraft("build")[0] == 0
    git(root, "commit", "-qam", "upgrade")
    upgrade = git(root, "rev-parse", "HEAD")
    assert xcraft("publish", "repos", "--to", "main")[0] == 0

    with monkeypatch.context() as patch:
        patch.setattr(remote, "transfer", interrupted)
        code, output = xcraft(*promote)
    assert code == 1
    assert not trees.read_manifest(storage, latest)
    git(root, "checkout", "-q", "master")
    code, output = xcraft(*promote, "--diverge-from", upgrade)
    assert code == 1
    assert f"the publication of {latest} from {upgrade} was interrupted" in " ".join(output.split())
    git(root, "checkout", "-q", "upgrade")
    code, output = xcraft(*promote)
    assert code == 0, output
    assert released.released_commit(Project.find(), "main", "9.0", stable) == upgrade


def should_publish_the_files_of_the_isos_in_the_repositories_published_before_them(root: Path, tmp_path: Path) -> None:
    config = (root / "xcraft.toml").read_text()
    (root / "xcraft.toml").write_text(config.replace("[iso]\n", '[iso]\ninstaller = ["bash"]\n'))
    assert xcraft("build", "--ids")[0] == 0
    signer = release_signer(project := Project.find())
    for netinstall in (False, True):
        (image := tmp_path / f"{netinstall}.iso").write_bytes(secrets.token_bytes(2048))
        tree = cache_image(project, image, signer=signer, netinstall=netinstall)
        if not netinstall:  # with the files of its network repository
            (tree / REPOSITORY).mkdir()
            (tree / REPOSITORY / ".treeinfo").write_text("[keys]\n")
    stage = f"treeinfo-{secrets.token_hex(4)}"
    for only in (["repos"], ["isos"], []):
        code, output = xcraft("publish", *only, "--to", "main", "--stage", stage)
        assert code == 0, output
    assert f"base/{ARCH}/.treeinfo" in trees.read_manifest(
        project.config.remote["main"], f"repos/9.0/{stage}/latest", trusted=signer
    )


def should_restore_the_builds_of_a_commit_of_the_main_branch(root: Path) -> None:
    (root / ".gitignore").write_text(".xcraft/\n")
    assert xcraft("publish", "repos", "--to", "main")[0] == 0  # the builds of master, as its CI pushes them
    commit_base(root, fetched=True)
    good = git(root, "rev-parse", "HEAD")
    git(root, "commit", "-q", "--allow-empty", "-m", "the same builds")
    same = git(root, "rev-parse", "HEAD")
    before = buildid.read(Project.find())
    # a broken update of trivial, and of with-deps, built against it
    edit(root, "broken")
    edit(root, "broken", name="with-deps")
    assert xcraft("build")[0] == 0  # which records what the builds find
    assert {n: i.build for n, i in buildid.read(Project.find()).items()} == {"trivial": 2, "with-deps": 2}
    git(root, "commit", "-qam", "broken")
    assert xcraft("publish", "repos", "--to", "main")[0] == 0
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    # reverted: both builds of before restored, dependency first, rather than numbered again
    git(root, "checkout", "-qb", "revert")
    git(root, "revert", "--no-edit", "HEAD")
    code, output = xcraft("reuse", "--from", good)
    assert code == 0, output
    text = " ".join(output.split())
    assert f"trivial: +b1 of 1.0-1 → +b1 of 1.0-1, restored from {good[:12]}" in text, output
    assert "go back to lower builds than those of master" in text
    assert "dnf distro-sync" in text
    ids = buildid.read(Project.find())
    assert all(ids[n].same(before[n]) and ids[n].restored_from == good for n in ("trivial", "with-deps")), ids
    builds = (root / "xcraft.builds").read_text()
    assert f'trivial.restored_from = "{good}"' in builds
    assert 'trivial.previous."1.0-1" = 2' in builds
    locked()
    assert xcraft("reuse", "--check")[0] == 0
    # never one the main remote storage lost, or has unsigned by a key it trusts: CI refuses it, and none is restored
    project = Project.find()
    storage, signer = project.config.remote["main"], release_signer(project)
    assert signer
    manifest = f"{build_path(project, 'with-deps', f'{ids["with-deps"].key}+b1', signer.key)}/{trees.MANIFEST}"
    assert remote.download(storage, manifest, root / ".xcraft/manifest")
    remote.delete(storage, [manifest])
    trees.forget()
    code, output = xcraft("reuse", "--check")
    assert code == 1
    assert "the main remote storage has no build signed by a key it trusts of with-deps +b1 on" in " ".join(
        output.split()
    )
    # nor kept from another commit than the one asked, when neither's is there
    code, output = xcraft("reuse", "--from", same)
    assert code == 1, output
    assert f"with-deps: the main remote storage has no build of {same[:12]} signed" in " ".join(output.split())
    assert "which the build IDs restore, and a restored build is never rebuilt" in " ".join(output.split())
    assert (root / "xcraft.builds").read_text() == builds
    code, output = xcraft("reuse", "--from", good)
    assert code == 0, output
    assert f"with-deps: the main remote storage has no build of {good[:12]} signed" in " ".join(output.split())
    assert buildid.read(Project.find())["with-deps"].build == 3
    remote.upload(storage, manifest, root / ".xcraft/manifest")
    trees.forget()
    assert xcraft("reuse", "--from", good)[0] == 0
    assert buildid.read(Project.find()) == ids
    # never of a commit out of the first-parent line of master, nor one not fetched
    git(root, "checkout", "-q", "-b", "side", good)
    git(root, "commit", "-q", "--allow-empty", "-m", "side")
    side = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "revert")
    restoring = (root / "xcraft.builds").read_text()
    for commit, why in (
        (side, "isn't a commit of the first-parent line of"),
        ("1" * 40, "isn't fetched"),
    ):
        (root / "xcraft.builds").write_text(
            restoring.replace(f'trivial.restored_from = "{good}"', f'trivial.restored_from = "{commit}"')
        )
        code, output = xcraft("build", "--ids", "--locked")
        assert code == 1
        assert f"trivial restores no build: {commit[:12]} {why}" in " ".join(output.split()), output
    (root / "xcraft.builds").write_text(restoring)
    # its builds, never made again
    shutil.rmtree(root / ".xcraft/cache/builds")
    code, output = xcraft("build", "--fetch=none")
    assert code == 1
    assert "It restores a build of master, which is never rebuilt" in " ".join(output.split()), output
    git(root, "commit", "-qam", "restore")
    # kept through the merge, then numbered after the highest on the next change
    git(root, "checkout", "-q", "master")
    git(root, "merge", "-q", "--no-ff", "revert")
    locked()
    merged = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    # accepted, and lost by the storage: never restored again, nor numbered again as it is
    remote.download(storage, manifest, root / ".xcraft/manifest")
    remote.delete(storage, [manifest])
    trees.forget()
    code, output = xcraft("reuse", "--from", good)
    assert code == 1
    assert "which the build IDs restore, and a restored build is never rebuilt" in " ".join(output.split())
    remote.upload(storage, manifest, root / ".xcraft/manifest")
    trees.forget()
    # verified with the history down to the commit it restores, which a shallow clone lacks
    git(root, "checkout", "-q", "-b", "shallow")
    git(root, "commit", "-q", "--allow-empty", "-m", "shallow")
    git(root, "update-ref", "refs/remotes/origin/master", "shallow")
    (root / ".git/shallow").write_text(git(root, "rev-parse", "HEAD") + "\n")
    code, output = xcraft("build", "--ids", "--locked")
    (root / ".git/shallow").unlink()
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    git(root, "checkout", "-q", "master")
    assert code == 1
    assert f"restores a build that can't be verified: {good[:12]} isn't fetched" in " ".join(output.split())
    # never rewritten without the commit it restores, or with another
    git(root, "checkout", "-q", "--detach", "HEAD^")
    git(root, "checkout", merged, "--", ".")
    unmarked = [line for line in (root / "xcraft.builds").read_text().splitlines() if ".restored_from" not in line]
    (root / "xcraft.builds").write_text("\n".join(unmarked) + "\n")
    git(root, "commit", "-qam", "rewritten without the restores")
    code, output = xcraft("build", "--ids", "--check-against", merged)
    assert code == 1
    assert "the build IDs would change, but --locked forbids it: trivial" in " ".join(output.split())
    git(root, "checkout", merged, "--", "xcraft.builds")
    builds = load_builds(Project.find())
    builds.ids["trivial"] = builds.ids["trivial"].model_copy(update={"restored_from": side})
    save_builds(Project.find(), builds)
    git(root, "commit", "-qam", "rewritten with another commit to restore")
    code, output = xcraft("build", "--ids", "--check-against", merged)
    assert code == 1
    assert "the build IDs would change, but --locked forbids it: trivial" in " ".join(output.split())
    # nor promoted with another commit than the one it restores, with the same builds
    git(root, "checkout", "-q", "--detach", merged)
    (root / "xcraft.builds").write_text((root / "xcraft.builds").read_text().replace(good, side))
    git(root, "commit", "-qam", "forged")
    code, output = xcraft("publish", "repos", "--to", "main", "--locked", "--fetch-only", "--stage", f"{STAGE}-ci")
    assert code == 1
    assert f"trivial +b1 restores a build that can't be verified: {side[:12]} isn't" in " ".join(output.split())
    # reused once accepted, like any build of master, still restoring its build
    git(root, "checkout", "-q", "-b", "reusing", "master")
    edit(root, "reusing")
    assert xcraft("reuse", "with-deps")[0] == 0
    deps = buildid.read(Project.find())["with-deps"]
    assert (deps.build, deps.reused, deps.restored_from) == (1, "manual", good)
    locked()
    assert xcraft("reuse", "--check")[0] == 0
    git(root, "checkout", "-q", "-f", "master")
    edit(root, "next")
    assert update() == {"trivial": 3, "with-deps": 3}
    assert not buildid.read(Project.find())["trivial"].restored_from


def should_need_the_signed_builds_of_the_packages_of_each_architecture_only(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    foreign = "linux/arm64" if PLATFORM != "linux/arm64" else "linux/amd64"
    config, other = root / "xcraft.toml", {"linux/arm64": "aarch64", "linux/amd64": "x86_64"}[foreign]
    config.write_text(config.read_text().replace(f'["{PLATFORM}"]', f'["{PLATFORM}", "{foreign}"]'))
    write_spec(root, "elsewhere")
    spec = root / "base/elsewhere/elsewhere.spec"
    spec.write_text(spec.read_text().replace("BuildArch: noarch\n", f"ExclusiveArch: {other}\n"))
    update()
    monkeypatch.setattr(publisher, "main_signer", lambda *_: None)
    with pytest.raises(BuildError) as error:
        _check_promoted_builds(Project.find().all_platforms())
    required = set(re.findall(r"(\S+) \+b1 on (\w+)", str(error.value)))
    assert required == {(n, a) for n in ("trivial", "with-deps") for a in (ARCH, other)} | {("elsewhere", other)}


def should_restore_only_the_builds_made_from_the_current_keys(root: Path) -> None:
    (root / ".gitignore").write_text(".xcraft/\n")
    assert xcraft("publish", "repos", "--to", "main")[0] == 0
    commit_base(root, fetched=True)
    base = git(root, "rev-parse", "HEAD")
    # with-deps reuses its build made again the same against a trivial updated, then changes
    for name in ("trivial", "with-deps"):
        edit(root, "changed", name=name)
        assert xcraft("build")[0] == 0
        git(root, "commit", "-qam", f"{name} changed")
        assert xcraft("publish", "repos", "--to", "main")[0] == 0
    accepting = git(root, "rev-parse", "HEAD^")
    git(root, "update-ref", "refs/remotes/origin/master", "master")
    old = buildid.parse_builds(git(root, "show", f"{accepting}:xcraft.builds")).ids["with-deps"]
    assert old.reused == "identical"
    # reverted: its build only accepting the current key is never restored, even when named
    git(root, "checkout", "-qb", "revert")
    git(root, "revert", "--no-edit", "HEAD")
    for names in ((), ("with-deps",)):
        code, output = xcraft("reuse", "--from", accepting, *names)
        assert code == 0, output
        i = buildid.read(Project.find())["with-deps"]
        assert (i.build, i.restored_from) == (3, None)
    exact = "+b1 requires an exact match of its original build key, and no accepts entry"
    assert f"with-deps: not restoring a build: {exact}" in " ".join(output.split())
    # nor recorded by hand, which the checks refuse offline
    reverted = (root / "xcraft.builds").read_text()
    builds = load_builds(Project.find())
    builds.ids["with-deps"] = old.model_copy(update={"restored_from": accepting, "reused": "manual"})
    save_builds(Project.find(), builds)
    code, output = xcraft("build", "--ids", "--locked")
    assert code == 1
    assert f"with-deps restores no build: {exact}" in " ".join(output.split())
    (root / "xcraft.builds").write_text(reverted)
    # the build of its key is, without the reuse it had then, once trivial is back to the build of its key too
    git(root, "checkout", base, "--", "base/trivial")
    assert xcraft("reuse", "--from", base)[0] == 0
    code, output = xcraft("reuse", "--from", accepting, "with-deps")
    assert code == 0, output
    restored = buildid.read(Project.find())["with-deps"]
    assert (restored.build, restored.key, restored.restored_from) == (old.build, old.key, accepting)
    assert (restored.accepts, restored.reused) == (None, None)
    locked()
    # never on a maintenance branch
    git(root, "checkout", "-q", "-f", "master")
    assert xcraft("branch", "maint", "9.0", "--at", accepting)[0] == 0
    git(root, "checkout", "-q", "maint/9.0")
    code, output = xcraft("reuse", "--from", accepting)
    assert code == 2
    assert "restoring builds is for the branches of master" in " ".join(output.replace("│", "").split())


def should_start_maintenance_and_embargo_branches_at_the_latest_published_commit(root: Path) -> None:
    (root / ".gitignore").write_text(".xcraft/\n")
    code, output = xcraft("publish", "repos", "--to", "main")  # of the platforms of the test, locking them
    assert code == 0, output
    commit_base(root, fetched=True)
    release = git(root, "rev-parse", "HEAD")
    # published again, from the commit: the same snapshot, republished, with the commit
    code, output = xcraft("publish", "repos", "--to", "main", "--locked")
    assert code == 0, output
    assert "republished the matching snapshot" in output
    edit(root, "after the release")
    git(root, "commit", "-qam", "after the release")
    # at the commit of its latest snapshot, with a first commit declaring the branch
    code, output = xcraft("branch", "maint", "--stage", STAGE)
    assert code == 0, output
    assert f"created maint/9.0 from {release[:12]}" in output
    assert git(root, "rev-parse", "maint/9.0^") == release
    assert git(root, "show", "maint/9.0:xcraft.toml").startswith('maintenance = "9.0"\n')
    assert "maint/9.0 exists already" in xcraft("branch", "maint", "--stage", STAGE)[1]
    # a fix of its own, from the release
    code, output = xcraft("branch", "maint", "xsa-1", "--stage", STAGE)
    assert code == 0, output
    assert git(root, "show", "maint/xsa-1:xcraft.toml").startswith('maintenance = "xsa-1"\n')
    assert "isn't letters, digits" in xcraft("branch", "maint", "../x", "--stage", STAGE)[1]
    # an embargo branch, and one from a release of another fix, whose declaration it replaces
    code, output = xcraft("branch", "embargo", "xsa-123", "--stage", STAGE)
    assert code == 0, output
    assert f"created embargo/xsa-123 from {release[:12]}" in output
    assert git(root, "rev-parse", "embargo/xsa-123^") == release
    config = git(root, "show", "embargo/xsa-123:xcraft.toml")
    assert config.startswith('embargo = "xsa-123"\n')
    assert "maintenance =" not in config
    code, output = xcraft("branch", "embargo", "xsa-124", "--at", "maint/xsa-1")
    assert f"from {git(root, 'rev-parse', 'maint/xsa-1')[:12]}" in output, output
    assert code == 0, output
    config = git(root, "show", "embargo/xsa-124:xcraft.toml")
    assert config.startswith('embargo = "xsa-124"\n')
    assert "maintenance =" not in config
    # a preview starts from the main branch only
    assert "declares a line already" in xcraft("branch", "preview", "qcow2", "--at", "maint/xsa-1")[1]
    # not from the inputs of the previous snapshot, its publication interrupted before writing those of its own
    storage, latest = Project.find().config.remote["main"], f"repos/9.0/{STAGE}/latest"
    signer = release_signer(Project.find())
    assert signer
    with Project.find().tmp_dir("inputs") as work:
        assert trees.download_tree(storage, upload.inputs_tree(latest), work)
        inputs = upload.SnapshotInputs.model_validate_json((work / upload.INPUTS).read_bytes())
        (work / upload.INPUTS).write_text(inputs.model_copy(update={"files": {}}).model_dump_json())
        trees.upload_tree(storage, upload.inputs_tree(latest), work, [upload.INPUTS], signer=signer)
    code, output = xcraft("branch", "embargo", "xsa-456", "--stage", STAGE)
    assert code == 1
    assert "was interrupted, so what it was made from isn't recorded: publish the stage again" in " ".join(
        output.split()
    )
    assert "no published snapshot in repos/9.0/nothing/latest" in xcraft("branch", "maint", "--stage", "nothing")[1]
    # of the stage of another remote storage, like the release one
    code, output = xcraft("branch", "maint", "--stage", STAGE, "--from", "dev")
    assert code == 1
    assert f"no published snapshot in repos/9.0/{STAGE}/latest has inputs signed by a key of remote.dev" in " ".join(
        output.split()
    )


def should_copy_the_metadata_of_the_latest_snapshot(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A snapshot has the metadata of the packages of the latest one, without downloading them, and the packages
    rebuilt since.
    """
    stage = f"metadata-{secrets.token_hex(4)}"
    (root / "xcraft.toml").write_text(f'{REMOTE}extra = ["bc"]\n')
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello"', 'echo "hello, rebuilt"'))
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    assert not [m for m in caplog.messages if "downloading " in m and ".rpm to " in m]
    # each manifest checked once
    manifests = [
        m.split()[1] for m in caplog.messages if m.startswith("downloading ") and f"/{trees.MANIFEST} to " in m
    ]
    assert len(manifests) == len(set(manifests))
    # the unchanged packages are already in latest
    latest = f"s3://xcraft/repos/9.0/{stage}/latest/"
    copied = [m.split(" to ")[-1] for m in caplog.messages if m.startswith("copying ") and f" to {latest}" in m]
    assert copied
    assert [f for f in copied if f.endswith(".rpm") and not Path(f).name.startswith(("trivial-", "with-deps-"))] == []
    # only those rebuilt, trivial and the package built against it, not the upstream ones
    local = {p.name for p in root.glob(".xcraft/publish/**/*.rpm")}
    assert local
    assert [name for name in local if not name.startswith(("trivial-", "with-deps-"))] == []
    storage = Project.find().config.remote["main"]
    latest = f"repos/9.0/{stage}/latest"
    manifest = trees.read_manifest(storage, latest)
    # trivial rebuilt, keeping its version-release: published rather than the previous build of the storage
    rpm = f"base/{ARCH}/trivial-1.0-1+b1.xcpng8.99.noarch.rpm"
    published = re.search(r"published (repos/\S+),", output)
    assert published, output
    for name in (published[1], latest):
        assert trees.read_manifest(storage, name)[rpm] == sha256_of(root / ".xcraft/publish" / rpm)
    assert remote.download(storage, f"{latest}/{rpm}", tmp_path / "rebuilt.rpm")
    assert sha256_of(tmp_path / "rebuilt.rpm") == sha256_of(root / ".xcraft/publish" / rpm)
    bc = resolve_image(Project.find()).packages["bc"]
    assert {f"base/{ARCH}/bc-{bc.evr}.{bc.arch}.rpm", f"base/Source/bc-{bc.evr}.src.rpm"} <= manifest.keys()
    for repo in (f"base/{ARCH}", "base/Source"):
        assert remote.download(storage, f"{latest}/{repo}/repodata/repomd.xml", tmp_path / repo / "repodata/repomd.xml")
        for href in repodata.files((tmp_path / repo / "repodata/repomd.xml").read_bytes()).values():
            assert remote.download(storage, f"{latest}/{repo}/{href}", tmp_path / repo / href)
        entries = repodata.read(tmp_path / repo)
        assert entries
        assert {f"{repo}/{repodata.location(e)}": pkgid for pkgid, e in entries.items()} == {
            f: digest for f, digest in manifest.items() if f.startswith(f"{repo}/") and f.endswith(".rpm")
        }
    # the packages of a repository, for its ISO
    rpms = {f: publisher.StoredFile(f"{latest}/{f}", digest) for f, digest in manifest.items() if f.endswith(".rpm")}
    publisher.materialize(storage, tmp_path / "packages", rpms, f"base/{ARCH}")
    assert {p.relative_to(tmp_path / "packages").as_posix() for p in (tmp_path / "packages").rglob("*.rpm")} == {
        f for f in rpms if f.startswith(f"base/{ARCH}/")
    }


def should_republish_the_latest_snapshot_only_when_nothing_changed(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stage = f"republish-{secrets.token_hex(4)}"
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    project = Project.find()
    project.config.publish.stage = stage
    for name in ("publish", "cache/builds", "cache/srpms", "cache/checks"):
        shutil.rmtree(project.state / name, ignore_errors=True)
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        summary = project.state.parent / "summary.md"
        code, output = xcraft(
            "publish", "repos", "--to", "main", "--stage", stage, "--locked", "--summary", str(summary)
        )
    assert code == 0, output
    assert "republished the matching snapshot" in output
    target = output.split("✓ published ")[1].split(",")[0]
    # its summary too, for CI
    assert f"/{target}/" in summary.read_text()
    assert not (project.state / "publish").exists()
    assert not (project.state / "cache/builds").exists()
    assert not any(
        "podman " in message or ("downloading " in message and ".rpm to " in message) for message in caplog.messages
    )
    storage = project.config.remote["main"]
    prefix = f"repos/9.0/{stage}"
    manifest = trees.read_manifest(storage, target)
    assert manifest
    # but their metalinks and .repo files, of their own trees
    own = {f for f in manifest if f.endswith((f"/{metalink.FILE}", ".repo"))}
    assert own
    assert {f: d for f, d in manifest.items() if f not in own} == {
        f: d for f, d in trees.read_manifest(storage, f"{prefix}/latest").items() if f not in own
    }
    for tree in (target, f"{prefix}/latest"):
        assert remote.download(storage, f"{tree}/xcraft-{stage}-{ARCH}.repo", project.state / "republished.repo")
        assert f"/{tree}/base/{ARCH}/" in (project.state / "republished.repo").read_text()
    # what it was made from is out of it
    assert not [f for f in manifest if "inputs" in f]
    assert trees.read_manifest(storage, upload.inputs_tree(f"{prefix}/latest")).keys() == {upload.INPUTS}

    signer = release_signer(project)
    assert signer
    project.config.publish.extra.append("bc")
    assert not upload.Uploader(project, storage, signer, build=False).republish([project], only="repos", isos=[])
    project.config.publish.extra.clear()
    # nor for dev mode, whose packages keep their signatures, even without development builds
    assert not upload.Uploader(project, storage, signer, build=False, dev=True).republish(
        [project], only="repos", isos=[]
    )
    # nor another latest snapshot than the one it was made from
    uploader = upload.Uploader(project, storage, signer, build=False)
    latest = trees.read_manifest(storage, f"{prefix}/latest")
    trees.write_manifest(storage, f"{prefix}/latest", {**latest, "other": "0" * 64}, signer=signer)
    assert not uploader.republish([project], only="repos", isos=[])
    trees.write_manifest(storage, f"{prefix}/latest", latest, signer=signer)
    assert uploader.republish([project], only="repos", isos=[])
    # nor with a package missing in the latest snapshot: assembled again, as the name of the copy, deleted
    remote.delete(storage, [f"{prefix}/latest/{next(f for f in manifest if f.endswith('.rpm'))}"])
    name = uploader.snapshot_name()
    assert not uploader.republish([project], only="repos", isos=[])
    assert not remote.listing(storage, f"{prefix}/{name}/")
    # nor with what it was made from changed
    remote.upload(storage, f"{upload.inputs_tree(f'{prefix}/latest')}/{upload.INPUTS}", root / "xcraft.toml")
    assert not uploader.republish([project], only="repos", isos=[])
    # a dated snapshot keeps its name, which its manifest reserves, when the storage lost its metadata
    remote.delete(storage, [f"{target}/{publisher.REPO}/Source/repodata/repomd.xml"])
    assert f"{prefix}/{uploader.snapshot_name()}" != target
    # assembled again, with a build of a package the storage lost: copied from the latest snapshot, which has it, and
    # downloaded from there in the output directory asked
    # of its own build, not of another test's in the storage they share
    tree, files = trees.read_tree(storage, build_path(project, "trivial", cache_keys(project)["trivial"], signer.key))
    lost = next(f for f in files if f.endswith(".rpm"))
    remote.delete(storage, [f"{tree}/{lost}"])
    out = root / "out"
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked", "--output", str(out))
    assert code == 0, output
    assert list(out.rglob(Path(lost).name))


def should_select_the_dated_snapshots_past_their_days() -> None:
    names = {"latest", "2026-01-01", "2026-01-01.2", "2026-01-01.10", "2026-02-01", "other"}
    assert upload.expired_snapshots(names, names, 30, date(2026, 3, 1)) == [
        "2026-01-01", "2026-01-01.10", "2026-01-01.2",
    ]  # fmt: skip
    # the latest one is kept, however old, and the order of the suffixes is numeric
    assert upload.expired_snapshots(names, names, 30, date(2026, 3, 5)) == [
        "2026-01-01", "2026-01-01.10", "2026-01-01.2",
    ]  # fmt: skip
    same_day = {"2026-01-01", "2026-01-01.2", "2026-01-01.10"}
    assert upload.expired_snapshots(same_day, same_day, 1, date(2026, 3, 1)) == ["2026-01-01", "2026-01-01.2"]
    # the latest complete one: not a newer one whose upload failed
    assert upload.expired_snapshots(same_day, {"2026-01-01.2"}, 1, date(2026, 3, 1)) == [
        "2026-01-01", "2026-01-01.10",
    ]  # fmt: skip


@needs_gpg
def should_remove_expired_snapshots_of_stages_with_snapshot_days(root: Path) -> None:
    stage = f"expiry-{secrets.token_hex(4)}"
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    project = Project.find()
    storage, signer = project.config.remote["main"], release_signer(project)
    assert signer
    # older ones, of the repositories and of the ISOs
    old = [f"{kind}/9.0/{stage}/{name}" for kind in ("repos", "isos") for name in ("2020-01-01", "2020-01-01.2")]
    for tree in old:
        remote.upload(storage, f"{tree}/file", root / "xcraft.toml")
        trees.write_manifest(storage, tree, {"file": sha256_of(root / "xcraft.toml")}, signer=signer)
    pages.update_pages(project, storage, [f"{tree}/" for tree in old])
    # kept without snapshot_days, like the stages of the releases
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked")
    assert code == 0, output
    assert [tree for tree in old if not trees.tree_exists(storage, tree)] == []
    (root / "xcraft.toml").write_text(f"{REMOTE}\n[publish.stages.{stage}]\nsnapshot_days = 30\n")
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked")
    assert code == 0, output
    # but the latest ISOs, which have no newer ones
    assert f"removed {', '.join(old[:3])}, published more than 30 days ago" in " ".join(output.split())
    for tree in old[:3]:
        assert not remote.listing(storage, f"{tree}/")
        assert f'href="{tree.rsplit("/", 1)[1]}/"' not in page(f"{tree.rsplit('/', 1)[0]}/")
    assert trees.tree_exists(storage, old[3])
    today = output.split(f"published repos/9.0/{stage}/")[1].split(",")[0]
    assert trees.tree_exists(storage, f"repos/9.0/{stage}/{today}")
    assert trees.tree_exists(storage, f"repos/9.0/{stage}/latest")


def should_keep_recent_versions_and_the_newest_older_ones() -> None:
    now = datetime(2026, 3, 1, tzinfo=UTC)
    older = {f"base/x/a-{v}.rpm": ("a", "noarch") for v in (1, 2, 3, 10)} | {"base/x/gone-1.rpm": ("gone", "noarch")}
    left = {
        "base/x/a-1.rpm": datetime(2026, 1, 1, tzinfo=UTC), "base/x/a-2.rpm": datetime(2026, 1, 2, tzinfo=UTC),
        "base/x/a-3.rpm": datetime(2026, 1, 2, 10, tzinfo=UTC), "base/x/a-10.rpm": datetime(2026, 2, 20, tzinfo=UTC),
        "base/x/gone-1.rpm": datetime(2026, 1, 1, tzinfo=UTC),
    }  # fmt: skip
    current = {("base/x", "a", "noarch")}
    # the recent ones, and the newest of the packages of the snapshot, however old: not those it does not have
    assert upload.kept_versions(older, left, current, Retention(days=30), now) == {"base/x/a-10.rpm"}
    # the newest by when they left, of the same day too, not by their names
    assert upload.kept_versions(older, left, current, Retention(days=30, keep=3), now) == {
        "base/x/a-3.rpm", "base/x/a-10.rpm",
    }  # fmt: skip
    assert upload.kept_versions(older, left, set(), Retention(days=30, keep=3), now) == {"base/x/a-10.rpm"}
    # all of them, without days
    assert upload.kept_versions(older, left, current, Retention(), now) == set(older)


def _versions(storage: Remote, tree: str) -> list[str]:
    """Return the versions of trivial in the snapshot `tree`, as its metadata lists them."""
    manifest = trees.read_manifest(storage, tree)
    known, _ = publisher.published_packages(Project.find(), storage, None, tree)
    return sorted(
        repodata.nevra(known[digest][0])[1].split("-")[0]
        for f, digest in manifest.items()
        if f.startswith(f"base/{ARCH}/trivial-") and digest in known
    )


@needs_gpg
def should_sign_all_the_metadata_of_a_cumulative_stage_again_after_a_key_rotation(root: Path, tmp_path: Path) -> None:
    stage, config = f"rotated-{secrets.token_hex(4)}", root / "xcraft.toml"
    config.write_text(
        f"{REMOTE.replace('build = false', 'build = true')}\n[publish.stages.{stage}]\nretention = {{ days = 30 }}\n"
    )
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    other = create_dev_key(Project.find(), "Other")
    config.write_text(config.read_text().replace('trusted_keys = ["', f'trusted_keys = ["{other.key}", "'))
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--dev-key")
    assert code == 0, output
    storage, latest = Project.find().config.remote["main"], f"repos/9.0/{stage}/latest"
    repomds = [f for f in trees.read_manifest(storage, latest, trusted=other) if f.endswith("/repomd.xml")]
    # that of the upstream source packages too, the same as before, which no key of ours signs
    assert "build/Source/repodata/repomd.xml" in repomds
    for f in repomds:
        for name in ("repomd.xml", "repomd.xml.asc"):
            assert remote.download(storage, f"{latest}/{f.removesuffix('repomd.xml')}{name}", tmp_path / name)
        assert signed_by(other.public_key(), other.key, tmp_path / "repomd.xml", tmp_path / "repomd.xml.asc"), f


@needs_gpg
def should_publish_again_what_the_storage_lost_of_the_latest_snapshot(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = f"lost-{secrets.token_hex(4)}"
    (root / "xcraft.toml").write_text(f'{REMOTE}extra = ["bc"]\n')
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    storage, latest = Project.find().config.remote["main"], f"repos/9.0/{stage}/latest"
    manifest = trees.read_manifest(storage, latest)
    # a package of ours, an upstream one, and metadata
    lost = [
        next(f for f in manifest if re.match(pattern, f))
        for pattern in (rf"base/{ARCH}/trivial-", rf"base/{ARCH}/bc-", rf"base/{ARCH}/repodata/.*-filelists")
    ]
    remote.delete(storage, [f"{latest}/{f}" for f in lost])
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    assert "the storage lost" in output
    assert lost[0] in output
    assert trees.read_manifest(storage, latest).keys() <= set(remote.listing(storage, f"{latest}/"))
    assert lost[0] in trees.read_manifest(storage, latest)
    # a cached build pushed only as its manifest lists it, and with the valid signatures of its packages, which a fetch
    # trusts from the manifest of the storage: one without, like those of older xcraft versions, built again by the
    # builds the publication runs first
    project = Project.find()
    signer = release_signer(project)
    assert signer
    key = cache_keys(project)["trivial"]
    path, signed = (
        build_path(project, "trivial", key, signer.key),
        signed_build_dir(project, signer.key, "trivial", key),
    )
    remote.delete(storage, [f"{path}/{trees.MANIFEST}"])
    (signed / trees.MANIFEST).unlink()
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", f"{stage}-unsigned")
    assert code == 0, output
    assert (signed / trees.MANIFEST).is_file()

    # but one damaged since the builds checked it refused
    def damaging(*args: object, **kwargs: object) -> object:
        built = builds(*args, **kwargs)
        (signed / rpm).write_bytes(bytes([package[0] ^ 1]) + package[1:])
        return built

    remote.delete(storage, [f"{path}/{trees.MANIFEST}"])
    rpm = next(signed.glob("RPMS/*/*.rpm")).relative_to(signed)
    package, builds = (signed / rpm).read_bytes(), cast("Callable[..., object]", scheduler.build)
    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "build", damaging)
        code, output = xcraft("publish", "repos", "--to", "main", "--stage", f"{stage}-refused")
    assert code == 1, output
    assert f"the packages of the cached build of trivial are not those of its manifest: {rpm.as_posix()}" in output
    assert not trees.tree_exists(storage, path, trusted=signer, signer=signer.key)
    # nor one with a package damaged before its manifest was written
    with (signed / rpm).open("ab") as damaged:
        damaged.write(b"damage")
    write_build_manifest(project, "trivial", key, signed, signer)
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", f"{stage}-damaged")
    assert code == 1, output
    assert "some packages of ours are not signed" in output
    assert not trees.tree_exists(storage, path, trusted=signer, signer=signer.key)


def should_refuse_one_architecture_only_in_cumulative_stages(root: Path) -> None:
    stage = f"partial-{secrets.token_hex(4)}"
    config = REMOTE.replace(f'["{PLATFORM}"]', '["linux/amd64/v2", "linux/arm64"]')
    (root / "xcraft.toml").write_text(f"{config}\n[publish.stages.{stage}]\nretention = {{}}\n")
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--arch", ARCH)
    assert code == 1, output
    assert "publish all the architectures, without --arch" in " ".join(output.split())


@needs_gpg
def should_keep_older_versions_in_cumulative_stages(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage = f"cumulative-{secrets.token_hex(4)}"
    (root / "xcraft.toml").write_text(f"{REMOTE}\n[publish.stages.{stage}]\nretention = {{ days = 30, keep = 2 }}\n")
    spec = root / "base/trivial/trivial.spec"
    project = Project.find()
    storage, latest = project.config.remote["main"], f"repos/9.0/{stage}/latest"
    names = []
    for version in ("1.0", "1.1", "1.2"):
        spec.write_text(re.sub(r"^Version: .*$", f"Version: {version}", spec.read_text(), flags=re.MULTILINE))
        code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
        assert code == 0, output
        names.append(output.split(f"published repos/9.0/{stage}/")[1].split(",")[0])
        # the dated snapshot is exact, the latest one has the older versions too, in its metadata
        assert _versions(storage, f"repos/9.0/{stage}/{names[-1]}") == [version]
    assert _versions(storage, latest) == ["1.0", "1.1", "1.2"]
    manifest = trees.read_manifest(storage, latest)
    sources = sorted(f for f in manifest if f.startswith("base/Source/trivial-"))
    assert [s.split("-")[1] for s in sources] == ["1.0", "1.1", "1.2"]
    # as if 1.0 and 1.1 left it long ago: 1.1 is kept, the newest older version of a package it has, 1.0 goes with
    # its source package, at the next publication, the latest snapshot republished
    signer = release_signer(project)
    assert signer
    assert trees.download_tree(storage, upload.inputs_tree(latest), root / "inputs")
    inputs = upload.SnapshotInputs.model_validate_json((root / "inputs" / upload.INPUTS).read_bytes())
    assert sorted(inputs.left) == sorted(f for f in manifest if "trivial-1.0-" in f or "trivial-1.1-" in f)
    old = inputs.model_copy(
        update={"left": {f: f"2020-01-0{2 if 'trivial-1.1-' in f else 1}T00:00:00+00:00" for f in inputs.left}}
    )
    with project.tmp_dir("inputs") as work:
        (work / upload.INPUTS).write_text(old.model_dump_json())
        trees.upload_tree(storage, upload.inputs_tree(latest), work, [upload.INPUTS], signer=signer)
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked")
    assert code == 0, output
    assert "republished the matching snapshot" in output
    assert _versions(storage, latest) == ["1.1", "1.2"]
    manifest = trees.read_manifest(storage, latest)
    assert sorted(f.split("-")[1] for f in manifest if f.startswith("base/Source/trivial-")) == ["1.1", "1.2"]
    assert not any("trivial-1.0-" in f for f in remote.listing(storage, f"{latest}/"))
    # published again unchanged, its metadata are the same, rather than new ones the hosts would download
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked")
    assert code == 0, output
    metadata = {f: d for f, d in manifest.items() if "/repodata/" in f}
    assert {f: d for f, d in trees.read_manifest(storage, latest).items() if "/repodata/" in f} == metadata
    # an older version the storage lost is dropped from its metadata
    lost = [f for f in remote.listing(storage, f"{latest}/") if re.match(rf"base/{ARCH}/trivial-1\.1-", f)]
    assert len(lost) == 1
    remote.delete(storage, [f"{latest}/{f}" for f in lost])
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--locked")
    assert code == 0, output
    assert lost[0] in output
    assert _versions(storage, latest) == ["1.2"]
    assert trees.read_manifest(storage, latest).keys() <= set(remote.listing(storage, f"{latest}/"))
    # a publication interrupted, which left it without its manifest, loses none of its older versions: they are in
    # what it was made from; 1.2 is kept, the newest older one
    remote.delete(storage, [f"{latest}/{trees.MANIFEST}"])
    # where the withdrawals cannot be checked, on a stage without them
    unchecked = root / "xcraft.toml"
    checking = unchecked.read_text()
    unchecked.write_text(checking.replace("retention = ", "withdrawals = false\nretention = "))
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    unchecked.write_text(checking)
    assert code == 1
    assert f"{latest} has files but no trusted manifest, so the withdrawals" in " ".join(output.split())
    # but one it replaced by other contents of the same name, here the source package of 1.2, whose binary stays
    (replaced,) = [f for f in remote.listing(storage, f"{latest}/") if f.startswith("base/Source/trivial-1.2-")]
    (root / "other").write_bytes(b"other contents")
    remote.upload(storage, f"{latest}/{replaced}", root / "other")
    spec.write_text(spec.read_text().replace("Version: 1.2", "Version: 1.3"))
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    assert _versions(storage, latest) == ["1.2", "1.3"]
    assert replaced in output
    assert replaced not in trees.read_manifest(storage, latest)
    # a lower version withdraws the higher ones, which the hosts would install rather than it: noarch ones too, for
    # one of the architecture
    noarch = spec.read_text()
    spec.write_text(noarch.replace("Version: 1.3", "Version: 1.2.9").replace("BuildArch: noarch\n", ""))
    # refused on a stage without withdrawals, unless asked
    toml = root / "xcraft.toml"
    withdrawing = toml.read_text()
    toml.write_text(withdrawing.replace("retention = ", "withdrawals = false\nretention = "))
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code != 0, output
    # with-deps too, built against it: out of git, the numbers are not given again
    assert (
        "it has lower versions than trivial-1.3-1+b1.xcpng8.99.noarch; it has other builds of "
        "with-deps-1.0-1+b1.xcpng8.99.noarch, so one number is given to two builds. --withdraw publishes the new "
        "snapshot anyway" in " ".join(output.split())
    )
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--withdraw")
    toml.write_text(withdrawing)
    assert code == 0, output
    assert "so they are withdrawn from" in " ".join(output.split())
    assert _versions(storage, latest) == ["1.2", "1.2.9"]
    spec.write_text(noarch)
    # signed by another key since, like after a rotation: the latest snapshot keeps the key of its older versions, for
    # the hosts to install them, under its fingerprint
    other = create_dev_key(project, "Other")
    config = root / "xcraft.toml"
    trusting = config.read_text()
    config.write_text(trusting.replace('trusted_keys = ["', f'trusted_keys = ["{other.key}", "'))
    storage = Project.find().config.remote["main"]
    # from its dated snapshot when the latest one has it not, lost by the storage, or replaced by a publication
    # interrupted
    remote.delete(storage, [f"{latest}/{KEY_FILE}"])
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--dev-key")
    assert code == 0, output
    assert _versions(storage, latest) == ["1.2", "1.2.9", "1.3"]
    rotated = signer_key_file(signer.key)
    assert rotated in trees.read_manifest(storage, latest, trusted=other)
    assert remote.download(storage, f"{latest}/{rotated}", root / rotated)
    assert (root / rotated).read_text() == signer.public_key()
    (repo,) = [f for f in remote.listing(storage, f"{latest}/") if f.endswith(".repo")]
    assert remote.download(storage, f"{latest}/{repo}", root / repo)
    assert f"/{latest}/{rotated}" in (root / repo).read_text()
    # until the last time it left, when signed by it again, then by another key again; from its dated snapshot when
    # the latest one has other contents under its name
    assert trees.download_tree(storage, upload.inputs_tree(latest), root / "rotated", trusted=other)
    first = upload.SnapshotInputs.model_validate_json((root / "rotated" / upload.INPUTS).read_bytes())
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    (root / "other.asc").write_text(other.public_key())
    remote.upload(storage, f"{latest}/{KEY_FILE}", root / "other.asc")
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--dev-key")
    assert code == 0, output
    assert trees.download_tree(storage, upload.inputs_tree(latest), root / "again", trusted=other)
    again = upload.SnapshotInputs.model_validate_json((root / "again" / upload.INPUTS).read_bytes())
    assert again.retired[rotated] > first.retired[rotated]
    assert remote.download(storage, f"{latest}/{rotated}", root / rotated)
    assert (root / rotated).read_text() == signer.public_key()
    # the build repository no longer published: its packages leave with its metadata, rather than older versions
    # listed by no metadata, which the next publications could not read
    manifest, listed = trees.read_manifest(storage, latest, trusted=other), prune.listing(storage, f"{latest}/")
    copied = {f.replace("base/", "build/", 1): d for f, d in manifest.items() if f.startswith(f"base/{ARCH}/")}
    for f in copied:
        assert remote.download(storage, f"{latest}/{f.replace('build/', 'base/', 1)}", root / "copied")
        remote.upload(storage, f"{latest}/{f}", root / "copied")
    sizes = {f: listed[f"{latest}/{f}"][0] for f in manifest} | {
        f: listed[f"{latest}/{f.replace('build/', 'base/', 1)}"][0] for f in copied
    }
    trees.write_manifest(storage, latest, manifest | copied, signer=other, sizes=sizes)
    # read in each of its repositories, for the check of the withdrawals, which compares them one by one
    repos = upload.published_repos(Project.find(), storage, latest, trees.read_manifest(storage, latest, trusted=other))
    assert repos[f"build/{ARCH}"] == repos[f"base/{ARCH}"] != {}
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage, "--dev-key")
    assert code == 0, output
    assert [f for f in trees.read_manifest(storage, latest, trusted=other) if f.startswith("build/")] == []
    # nor when the metadata of the packages it publishes cannot be read, lost by the storage once uploaded: the
    # publication fails, rather than a latest snapshot whose metadata miss them
    read = upload.published_packages

    def losing(
        project: Project, storage: Remote, signer: Signer | None, tree: str | None = None, *args: dict[str, str]
    ) -> tuple[dict[str, tuple[repodata.Entry, str]], dict[str, str]]:
        if tree != latest:
            manifest = trees.read_manifest(storage, tree or latest)
            remote.delete(storage, [f"{tree}/{f}" for f in manifest if f.startswith(f"base/{ARCH}/repodata/")])
        return read(project, storage, signer, tree, *args)

    with monkeypatch.context() as patch:
        patch.setattr(upload, "published_packages", losing)
        spec.write_text(spec.read_text().replace("Version: 1.3", "Version: 1.3.1"))
        code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 1
    assert "so these packages can't be listed in the metadata of the repositories" in " ".join(output.split())
    assert _versions(storage, latest) == ["1.2", "1.2.9", "1.3"]
    spec.write_text(spec.read_text().replace("Version: 1.3.1", "Version: 1.3"))
    # nor when the metadata of an older version cannot be read: the publication fails
    primary = next(
        f for f in trees.read_manifest(storage, latest) if f.startswith(f"base/{ARCH}/repodata/") and "-primary." in f
    )
    remote.delete(storage, [f"{latest}/{primary}"])
    spec.write_text(spec.read_text().replace("Version: 1.3", "Version: 1.4"))
    # nor, on a stage without withdrawals, checked for them
    checking = config.read_text()
    config.write_text(checking.replace("retention = ", "withdrawals = false\nretention = "))
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    config.write_text(checking)
    assert code == 1
    assert f"the metadata of base/{ARCH} in {latest} can't be read, so the withdrawals" in " ".join(output.split())
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 1
    assert "so these older versions can't be kept" in " ".join(output.split())
    # nor when, without its manifest, what it was made from is signed by a key no longer trusted
    assert trees.download_tree(storage, upload.inputs_tree(latest), root / "failed")
    inputs = upload.SnapshotInputs.model_validate_json((root / "failed" / upload.INPUTS).read_bytes())
    remote.delete(storage, [f"{latest}/{trees.MANIFEST}"])
    config.write_text(trusting)
    with project.tmp_dir("inputs") as work:
        (work / upload.INPUTS).write_text(inputs.model_dump_json())
        trees.upload_tree(storage, upload.inputs_tree(latest), work, [upload.INPUTS], signer=other)
    trees.forget()
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 1
    assert "has a manifest that no trusted key signs, so the older versions" in " ".join(output.split())


@needs_gpg
def should_publish_metalinks_with_mirrors_and_previous_metadata(root: Path, tmp_path: Path) -> None:
    stage = f"metalinks-{secrets.token_hex(4)}"
    mirror = "https://mirror.example/xcp-ng"
    (root / "xcraft.toml").write_text(
        f'{REMOTE}\n[publish.stages.{stage}]\nmirrors = ["{mirror}/"]\nretention = {{ days = 30 }}\n'
    )
    storage = Project.find().config.remote["main"]
    repo, latest = f"base/{ARCH}/repodata", f"repos/9.0/{stage}/latest"

    def read(tree: str, file: str) -> bytes:
        assert remote.download(storage, f"{tree}/{repo}/{file}", tmp_path / file)
        assert sha256_of(tmp_path / file) == trees.read_manifest(storage, tree)[f"{repo}/{file}"]
        return (tmp_path / file).read_bytes()

    hashes = []
    for version in ("1.0", "1.1"):
        spec = root / "base/trivial/trivial.spec"
        spec.write_text(re.sub(r"^Version: .*$", f"Version: {version}", spec.read_text(), flags=re.MULTILINE))
        code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
        assert code == 0, output
        name = output.split(f"published repos/9.0/{stage}/")[1].split(",")[0]
        dated = f"repos/9.0/{stage}/{name}"
        # the dated snapshot on our server only, the latest one on the mirrors first
        for tree, servers in ((dated, [WEB]), (latest, [mirror, WEB])):
            text = read(tree, metalink.FILE).decode()
            assert re.findall(r'preference="\d+">([^<]*)<', text) == [
                f"{server}/{tree}/{repo}/repomd.xml" for server in servers
            ]
            assert (
                re.findall(r'<hash type="sha256">([0-9a-f]{64})</hash>', text)[0]
                == hashlib.sha256(read(tree, "repomd.xml")).hexdigest()
            )
        hashes.append(hashlib.sha256(read(latest, "repomd.xml")).hexdigest())
    # with the previous repomd.xml of the latest snapshot as an alternate
    assert (
        re.findall(r'<hash type="sha256">([0-9a-f]{64})</hash>', read(latest, metalink.FILE).decode()) == hashes[::-1]
    )


@needs_gpg
def should_prune_the_builds_no_publication_has(root: Path, tmp_path: Path) -> None:
    # a bucket of its own: the others have the builds of the tests running meanwhile
    garage("bucket", "create", bucket := f"xcraft-prune-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    garage("bucket", "website", "--allow", bucket)
    web = f"http://{bucket}.web.garage.localhost:{WEB_PORT}"
    (root / "xcraft.toml").write_text(REMOTE.replace(WEB, web).replace('bucket = "xcraft"\n', f'bucket = "{bucket}"\n'))
    code, published_output = xcraft("publish", "repos", "--to", "main")
    assert code == 0, published_output
    project = Project.find()
    storage, signer = project.config.remote["main"], release_signer(project)
    assert signer
    manifests = [f for f in remote.listing(storage, f"{prune.BUILDS}/") if f.endswith(f"/{trees.MANIFEST}")]
    published = [f"{prune.BUILDS}/{f.removesuffix(f'/{trees.MANIFEST}')}" for f in manifests]
    assert published
    # a build no publication has, with the public key of its signer, like the publications, and one pushed again
    # with other files, whose previous generation is garbage
    unpublished, again = (f"{prune.BUILDS}/{signer.key}/{ARCH}/{name}/key" for name in ("unpublished", "again"))
    for name in ("a.rpm", "b.rpm"):
        (tmp_path / name).write_text(name)
    (tmp_path / KEY_FILE).write_text(signer.public_key())
    trees.upload_tree(storage, unpublished, tmp_path, ["a.rpm", KEY_FILE], signer=signer)
    trees.upload_tree(storage, again, tmp_path, ["a.rpm"], signer=signer)
    first = trees.read_tree(storage, again, trusted=signer)[0]
    written = remote.modified(storage, f"{again}/{trees.MANIFEST}")
    assert written
    between = written + timedelta(seconds=1)  # the dates of the storage are in seconds
    time.sleep(max(0, (between - datetime.now(UTC)).total_seconds()))
    trees.forget()
    trees.upload_tree(storage, again, tmp_path, ["b.rpm"], signer=signer)
    found = prune.pruned(storage, 0, between)
    assert found.trees == [unpublished]
    assert sorted(found.files) == sorted(
        [f"{first}/a.rpm", *(f"{unpublished}/{f}" for f in remote.listing(storage, f"{unpublished}/"))]
    )
    # but while another generation of it is being pushed, its fresh files written, not its manifest yet
    fresh = f"{unpublished}/{secrets.token_hex(32)}/b.rpm"
    remote.upload(storage, fresh, tmp_path / "b.rpm")
    found = prune.pruned(storage, 0, between)
    assert unpublished not in found.trees
    assert fresh not in found.files
    remote.delete(storage, [fresh])
    # a dry run removes nothing
    code, output = xcraft("prune", "--to", "main", "--keep-days", "0", "-n")
    assert code == 0, output
    assert f"would remove {unpublished}" in output
    assert remote.listing(storage, f"{unpublished}/")
    # a latest snapshot without its manifest, as while a cumulative one changes, keeps its builds by what it was
    # made from, its dated snapshot gone
    dated, latest = re.findall(r"published (repos/\S+), and as (repos/\S+)", published_output)[0]
    upload.remove_trees(project, storage, [dated])
    remote.delete(storage, [f"{latest}/{trees.MANIFEST}"])
    # a publication which cannot be read may need any build: nothing is removed
    unreadable = f"repos/9.0/unreadable/2026-12-26/{trees.MANIFEST}"
    (tmp_path / "unreadable").write_text("not a manifest")
    remote.upload(storage, unreadable, tmp_path / "unreadable")
    code, output = xcraft("prune", "--to", "main", "--keep-days", "0")
    assert code == 1
    assert f"{unreadable} can't be read, so nothing is removed" in " ".join(output.split())
    # but its removal is advised, and unblocks it
    advised = "unpublish --to main --stage unreadable --snapshot 2026-12-26"
    assert f"xcraft {advised}" in " ".join(output.split())
    code, output = xcraft(*advised.split())
    assert code == 0, output
    with pytest.raises(BuildError, match=r"manifest.asc can't be read"):  # listed, but not read, by another URL
        prune.pruned(storage.model_copy(update={"url": f"{web}/elsewhere"}), 0, datetime.now(UTC))
    with pytest.raises(BuildError, match=r"manifest.asc can't be read.*http://127.0.0.1:1/"):  # nor sent
        prune.pruned(storage.model_copy(update={"url": "http://127.0.0.1:1"}), 0, datetime.now(UTC))
    inputs = upload.inputs_tree(latest)
    # of the generation its manifest names, rather than of an earlier one, like that of the pending publication
    moved = f"{trees.read_tree(storage, inputs)[0].removeprefix(f'{inputs}/')}/{upload.INPUTS}"
    assert remote.download(storage, f"{inputs}/{moved}", tmp_path / upload.INPUTS)
    remote.delete(storage, [f"{inputs}/{moved}"])
    code, output = xcraft("prune", "--to", "main", "--keep-days", "0")
    assert code == 1
    assert f"{upload.INPUTS} can't be read" in " ".join(output.split())
    # nor with those of other contents than its manifest says
    (tmp_path / "other.json").write_text(upload.SnapshotInputs(keys={}, files={}).model_dump_json())
    remote.upload(storage, f"{inputs}/{moved}", tmp_path / "other.json")
    code, output = xcraft("prune", "--to", "main", "--keep-days", "0")
    assert code == 1
    assert f"{upload.INPUTS} can't be read" in " ".join(output.split())
    remote.upload(storage, f"{inputs}/{moved}", tmp_path / upload.INPUTS)
    assert remote.listing(storage, f"{unpublished}/")
    # a snapshot which lost its manifest keeps what is like its files: the build of a.rpm, of the same size
    remnant = "repos/9.0/incoming/2020-01-01"
    remote.upload(storage, f"{remnant}/base/{ARCH}/a.rpm", tmp_path / "a.rpm")
    found = prune.pruned(storage, 0, datetime.now(UTC) + timedelta(days=1))
    assert unpublished not in found.trees
    # and so does a build an earlier generation of which has them, with their packages, pushed again since
    assert again not in found.trees
    assert f"{first}/a.rpm" not in found.files
    remote.delete(storage, [f"{remnant}/base/{ARCH}/a.rpm"])
    # without grace, what no publication has goes: the published builds stay
    code, output = xcraft("prune", "--to", "main", "--keep-days", "0")
    assert code == 0, output
    assert not remote.listing(storage, f"{unpublished}/")
    assert not remote.listing(storage, f"{again}/")
    trees.forget()
    assert [tree for tree in published if not trees.tree_exists(storage, tree, trusted=signer)] == []
    with urllib.request.urlopen(f"{web}/{prune.BUILDS}/{signer.key}/{ARCH}/") as response:  # noqa: S310, the test garage
        assert 'href="unpublished/"' not in response.read().decode()
    # nothing more to prune
    code, output = xcraft("prune", "--to", "main", "--keep-days", "0")
    assert code == 0, output
    assert "removed 0 builds, 0 ISOs, 0 files" in output


def should_cancel_the_uploads_unfinished_for_a_day_when_pruning(root: Path) -> None:
    garage("bucket", "create", bucket := f"xcraft-prune-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    garage("bucket", "website", "--allow", bucket)
    web = f"http://{bucket}.web.garage.localhost:{WEB_PORT}"
    (root / "xcraft.toml").write_text(REMOTE.replace(WEB, web).replace('bucket = "xcraft"\n', f'bucket = "{bucket}"\n'))
    project = Project.find()
    storage = project.config.remote["main"]
    path = f"{prune.ISOS}/{ARCH}/key/image.iso"
    with remote.s3_client(storage, "upload") as s3:  # like one whose cancellation fails too, the disk being full
        upload_id = s3.create_multipart_upload(Bucket=bucket, Key=path)["UploadId"]
        s3.upload_part(Bucket=bucket, Key=path, UploadId=upload_id, PartNumber=1, Body=b"part")
    now = datetime.now(UTC)
    # it may be running
    assert prune.pruned(storage, 0, now).uploads == ()
    found = prune.pruned(storage, 15, now + timedelta(days=prune.UNFINISHED, minutes=1))
    assert found.uploads == (remote.Unfinished(path, upload_id),)
    prune.prune(project, storage, found)
    assert remote.unfinished_uploads(storage, now + timedelta(minutes=1)) == []
    # gone meanwhile, cancelled by another command
    remote.cancel(storage, found.uploads)


@needs_gpg
def should_prune_the_pushed_isos_no_snapshot_has(root: Path, tmp_path: Path) -> None:
    garage("bucket", "create", bucket := f"xcraft-prune-{secrets.token_hex(4)}")
    garage("bucket", "allow", "--read", "--write", bucket, "--key", "test")
    garage("bucket", "website", "--allow", bucket)
    web = f"http://{bucket}.web.garage.localhost:{WEB_PORT}"
    (root / "xcraft.toml").write_text(REMOTE.replace(WEB, web).replace('bucket = "xcraft"\n', f'bucket = "{bucket}"\n'))
    project = Project.find()
    storage, signer = project.config.remote["main"], release_signer(project)
    assert signer
    # two ISOs pushed, the first one copied in a snapshot of the ISOs, the second, of the same size, in none
    published, unpublished = (f"{prune.ISOS}/{ARCH}/{name}" for name in ("published", "unpublished"))
    for tree, content in ((published, "first"), (unpublished, "other")):
        (tmp_path / "image.iso").write_text(content)
        trees.upload_tree(storage, tree, tmp_path, ["image.iso"], signer=signer)
    (tmp_path / "xcp-ng.iso").write_text("first")
    trees.upload_tree(storage, "isos/9.0/incoming/2026-01-01", tmp_path, ["xcp-ng.iso"], signer=signer)
    written = remote.modified(storage, f"{unpublished}/{trees.MANIFEST}")
    assert written
    between = written + timedelta(seconds=1)  # the dates of the storage are in seconds
    # kept in the grace period, removed after it
    assert prune.pruned(storage, 1, between).trees == []
    assert prune.pruned(storage, 0, between).trees == [unpublished]
    time.sleep(max(0, (between - datetime.now(UTC)).total_seconds()))
    code, output = xcraft("prune", "--to", "main", "--keep-days", "0")
    assert code == 0, output
    assert "removed 0 builds, 1 ISOs" in output
    assert not remote.listing(storage, f"{unpublished}/")
    trees.forget()
    assert trees.tree_exists(storage, published, trusted=signer)


def _stats(directory: Path) -> dict[str, tuple[int, float, int]]:
    """Return the sizes, dates and modes of the files of `directory`, as rsync compares them, by path."""
    return {
        p.relative_to(directory).as_posix(): (p.stat().st_size, p.stat().st_mtime, p.stat().st_mode)
        for p in directory.rglob("*")
        if p.is_file()
    }


@needs_gpg
def should_mirror_the_latest_snapshot_of_a_stage(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage = f"mirror-{secrets.token_hex(4)}"
    spec = root / "base/trivial/trivial.spec"
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    storage, latest = Project.find().config.remote["main"], f"repos/9.0/{stage}/latest"
    copy = tmp_path / "copy"
    code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 0, output
    assert f"copied {latest}" in output
    link = copy / latest
    assert link.is_symlink()
    manifest = trees.read_manifest(storage, latest)
    assert {f: sha256_of(link / f) for f in manifest} == manifest
    # the dates of the storage, and fixed modes
    rpm = next(f for f in manifest if f.endswith(".rpm"))
    date = remote.modified(storage, f"{latest}/{rpm}")
    assert date
    assert (link / rpm).stat().st_mtime == date.timestamp()
    assert {oct(p.stat().st_mode & 0o777) for p in link.resolve().rglob("*")} == {"0o644", "0o755"}
    code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 0, output
    assert "is up to date" in output
    # but not without its manifest, removed here meanwhile, which xcraft mirror --check reports: copied again in
    # another directory, the one an rsync session may read kept until switched from
    old = link.resolve()
    (link / trees.MANIFEST).unlink()
    code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 0, output
    assert f"copied {latest}" in output
    assert (link / trees.MANIFEST).read_bytes() == trees.manifest_bytes(storage, latest)
    assert link.resolve() != old
    assert old.exists()
    # a new publication: the files it did not change are hard links to those of the previous version, kept
    first = link.resolve()
    # damaged here meanwhile, of the same size and date
    damaged = first / next(f for f in manifest if f.startswith("RPM-GPG-KEY"))
    stat = damaged.stat()
    damaged.write_bytes(b"x" * stat.st_size)
    os.utime(damaged, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    spec.write_text(spec.read_text().replace("Version: 1.0", "Version: 1.1"))
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 0, output
    assert link.resolve() != first
    assert first.exists()
    key = next(f for f in trees.read_manifest(storage, latest) if f.startswith("RPM-GPG-KEY"))
    assert sha256_of(link / key) == manifest[key]
    kept = next(f for f, d in trees.read_manifest(storage, latest).items() if manifest.get(f) == d and f != key)
    assert (link / kept).stat().st_ino == (first / kept).stat().st_ino
    # the versions switched from kept for a day, for the long rsync sessions: two switches ago too, but not older,
    # removed by any run, up to date too, with what the runs interrupted left
    assert old.exists()
    os.utime(old, (0, 0))
    (link.parent / ".latest-interrupted.part").mkdir()
    # nor the current one, however old, in a directory reached by a symlink
    current = link.resolve()
    os.utime(current, (0, 0))
    (tmp_path / "linked").symlink_to(copy)
    code, output = xcraft("mirror", str(tmp_path / "linked"), "--stage", stage)
    assert code == 0, output
    assert "is up to date" in output
    assert current.exists()
    assert not old.exists()
    assert first.exists()
    assert list(link.parent.glob("*.part")) == []
    # made again from scratch, the copy is the same for rsync
    again = tmp_path / "again"
    code, output = xcraft("mirror", str(again), "--stage", stage)
    assert code == 0, output
    assert _stats((again / latest).resolve()) == _stats(link.resolve())
    code, output = xcraft("mirror", str(tmp_path / "nowhere"), "--stage", stage, "--check")
    assert code == 1
    assert "no copy of the latest snapshots of the stage in" in " ".join(output.split())
    # checked against its manifests: the damaged files downloaded again, the others reported
    code, output = xcraft("mirror", str(copy), "--stage", stage, "--check")
    assert code == 0, output
    (link / key).chmod(0o644)
    (link / key).write_text("damaged")
    (link / "extra").write_text("extra")
    code, output = xcraft("mirror", str(copy), "--stage", stage, "--check")
    assert code == 1
    assert f"✗ {latest}/{key}: damaged" in output
    assert f"✗ {latest}/extra: not in the manifest" in output
    assert sha256_of(link / key) == trees.read_manifest(storage, latest)[key]
    (link / "extra").unlink()
    code, output = xcraft("mirror", str(copy), "--stage", stage, "--check")
    assert code == 0, output
    # not repaired from a storage which has it damaged too, the download rejected not left in the copy
    good = tmp_path / "good"
    shutil.copy(link / key, good)
    (link / key).write_text("damaged")
    remote.upload(storage, f"{latest}/{key}", link / key)
    code, output = xcraft("mirror", str(copy), "--stage", stage, "--check")
    assert code == 1
    assert f"✗ {latest}/{key}: not repaired" in output
    assert [p.name for p in link.resolve().rglob("*.part")] == []
    remote.upload(storage, f"{latest}/{key}", good)
    xcraft("mirror", str(copy), "--stage", stage, "--check")
    assert (link / key).read_bytes() == good.read_bytes()
    # nor is the copy of a failed run, made again, left, nor that of a run interrupted before
    (link.parent / ".latest-interrupted.part").mkdir()
    (tmp_path / "damaged").write_text("damaged")
    remote.upload(storage, f"{latest}/{key}", tmp_path / "damaged")
    (link / trees.MANIFEST).unlink()
    code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 1
    assert "is missing or corrupted in the storage" in output
    assert list(link.parent.glob("*.part")) == []
    remote.upload(storage, f"{latest}/{key}", good)
    code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 0, output
    # a snapshot not signed by a trusted key fails, its copy left as it is, and the others made
    untrusted = tmp_path / "untrusted"
    untrusted.write_text("not signed")
    manifests = [f"{tree}/{trees.MANIFEST}" for tree in (f"isos/9.0/{stage}/latest", latest)]
    remote.upload(storage, manifests[0], untrusted)
    code, output = xcraft("mirror", str(tmp_path / "repos-only"), "--stage", stage)
    assert code == 1
    assert f"{manifests[0]} isn't signed by a trusted key" in " ".join(output.split())
    assert _stats((tmp_path / "repos-only" / latest).resolve()) == _stats(link.resolve())
    # like a snapshot the storage fails to give
    with monkeypatch.context() as patch:
        modified = remote.modified

        def failing(storage: Remote, path: str) -> datetime | None:
            if path.startswith(latest):
                msg = f"{path}: timed out"
                raise remote.RemoteError(msg)
            return modified(storage, path)

        patch.setattr(remote, "modified", failing)
        code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 1
    assert f"{manifests[1]}: timed out; {manifests[0]} isn't signed by a trusted key" in " ".join(output.split())
    remote.upload(storage, manifests[1], untrusted)
    current = link.resolve()
    code, output = xcraft("mirror", str(copy), "--stage", stage)
    assert code == 1
    assert f"{manifests[1]} isn't signed by a trusted key" in " ".join(output.split())
    assert link.resolve() == current
    remote.delete(storage, manifests[:1])
    remote.upload(storage, manifests[1], link / trees.MANIFEST)
    # a publication finished during the copy, its manifest dated otherwise after it than before: not switched to
    real = remote.modified
    dated = iter(range(1, 10))

    def later(storage: Remote, path: str) -> datetime | None:
        date = real(storage, path)
        return date + timedelta(seconds=next(dated)) if date and path.endswith(trees.MANIFEST) else date

    monkeypatch.setattr(remote, "modified", later)
    project = Project.find()
    project.config.publish.stage = stage
    with pytest.raises(BuildError, match="was published again while it was copied"):
        mirror.mirrored(project, storage, tmp_path / "raced", key_signer(project))
    assert not list((tmp_path / "raced" / latest).parent.iterdir())
    monkeypatch.undo()
    # an overlapping run, like a periodic one during that of a publication, waits for the first one to finish, and so
    # does a check repairing the copy during another one
    project.config.publish.stage = stage
    copy, signer = tmp_path / "overlapped", key_signer(project)
    download, overlapping = remote.download, ThreadPoolExecutor(1)
    second: list[Callable[[], list[str]]] = []
    runs: list[Future[list[str]]] = []

    def overlapped(storage: Remote, path: str, dest: Path) -> bool:
        if second:
            runs.append(overlapping.submit(second.pop()))
            with pytest.raises(TimeoutError):
                runs[-1].result(timeout=1)
        return download(storage, path, dest)

    monkeypatch.setattr(remote, "download", overlapped)
    with overlapping:
        second.append(lambda: mirror.mirrored(project, storage, copy, signer))
        assert mirror.mirrored(project, storage, copy, signer) == [latest]
        assert runs[-1].result() == []
        (copy / latest / key).unlink()
        second.append(lambda: mirror.checked(project, storage, copy, signer))
        assert mirror.checked(project, storage, copy, signer) == [f"{latest}/{key}: missing"]
        assert runs[-1].result() == []


def should_publish_pushed_isos_and_their_signatures_by_copy_without_downloading_them(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # signed once made, like by the build jobs of CI, which push them for the publication
    project = Project.find()
    signer = release_signer(project)
    assert signer
    images = {}
    for netinstall in (False, True):
        images[netinstall] = tmp_path / f"test-{netinstall}.iso"
        images[netinstall].write_bytes(secrets.token_bytes(2048))
        tree = cache_image(project, images[netinstall], signer=signer, netinstall=netinstall)
        if not netinstall:  # with the files of its network repository
            (tree / REPOSITORY).mkdir()
            (tree / REPOSITORY / ".treeinfo").write_text("[keys]\n")
    storage = project.config.remote["dev"]
    names = {netinstall: iso_name(project, netinstall=netinstall, signer=signer) for netinstall in (False, True)}
    # or by the publication making them, under the names they are made with, rather than those of a template edited
    # meanwhile
    made = snapshot_isos

    def editing(
        project: Project,
        snapshot: Path,
        checkout: publisher.CheckoutState,
        dest: Path,
        *,
        signer: Signer | None,
        dev: str | None = None,
    ) -> dict[Path, str]:
        isos = made(project, snapshot, checkout, dest, signer=signer, dev=dev)
        (root / "iso" / "edited").write_text("edited")
        return isos

    with monkeypatch.context() as patch:
        patch.setattr("xcraft.distribution.iso.snapshot_isos", editing)
        stored, _, _ = pushed_snapshot_isos(
            [project], tmp_path / "made", publisher.checkout_state(project), storage, {}, signer=signer, dev=None,
            fetch_only=False,
        )  # fmt: skip
    assert stored.keys() == {*names.values(), *(f"{name}.asc" for name in names.values())}
    (root / "iso" / "edited").unlink()
    code, output = xcraft("push", "isos")
    assert code == 0, output
    assert "0 ISOs pushed, 2 already" in output
    # selected under the names of their keys, though a template changes once they are read
    reads = []

    def changing(
        project: Project,
        *,
        netinstall: bool,
        volid: str | None,
        signer: Signer | None,
        dev: str | None = None,
        nocheck: bool = False,
        keep: bool = False,
        partial: dict[str, str] | None = None,
    ) -> str:
        key = iso_key(
            project, netinstall=netinstall, volid=volid, signer=signer, dev=dev, nocheck=nocheck, keep=keep,
            partial=partial,
        )  # fmt: skip
        reads.append(key)
        if len(reads) == 2 * len(project.all_platforms()):
            (root / "iso" / "edited").write_text("edited")
        return key

    with monkeypatch.context() as patch:
        patch.setattr("xcraft.distribution.iso.iso_key", changing)
        pushed = pushed_isos(project, storage, signer=signer)
    (root / "iso" / "edited").unlink()
    assert pushed.keys() == {*names.values(), *(f"{name}.asc" for name in names.values()), f"base/{ARCH}/.treeinfo"}
    # none of them in the snapshot, copied in the storage, and listed in its checksums
    snapshot = tmp_path / "snapshot"
    project.config.publish.stage = f"pushed-{secrets.token_hex(4)}"
    keys = iso_inputs(project, signer=signer)
    checkout = publisher.checkout_state(project)
    selected, repository, published = pushed_snapshot_isos(
        [project], snapshot, checkout, storage, {}, signer=signer, dev=None, fetch_only=True
    )
    assert (selected | repository, published) == (pushed, keys)
    # and the files of the network repository of the full one, for the repositories of the snapshot
    assert repository.keys() == {f"base/{ARCH}/.treeinfo"}
    assert repository[f"base/{ARCH}/.treeinfo"].digest == hashlib.sha256(b"[keys]\n").hexdigest()
    # with the keys of those selected, rather than of a template edited since, which the next publication would
    # take for its own
    (root / "iso" / "edited").write_text("edited")
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        upload.Uploader(project, storage, signer, build=False).upload_isos(
            snapshot, "pushed", published, stored=selected
        )()
    inputs = upload.inputs_tree(f"isos/9.0/{project.config.publish.stage}/latest")
    assert trees.download_tree(storage, inputs, tmp_path / "inputs", trusted=signer)
    assert upload.SnapshotInputs.model_validate_json((tmp_path / "inputs" / upload.INPUTS).read_bytes()).keys == keys
    assert iso_inputs(project, signer=signer) != keys
    (root / "iso" / "edited").unlink()
    assert not any(m.startswith("uploading ") and ".iso" in m for m in caplog.messages)
    tree = f"isos/9.0/{project.config.publish.stage}/pushed"
    manifest = trees.read_manifest(storage, tree, trusted=signer)
    assert manifest.keys() == {*selected, upload.SUMS, f"{upload.SUMS}.asc"}
    sums = tmp_path / upload.SUMS
    assert remote.download(storage, f"{tree}/{upload.SUMS}", sums)
    # by file name
    expected = [f"{sha256_of(images[n])}  {names[n]}" for n in sorted((False, True), key=lambda n: names[n])]
    assert sums.read_text().splitlines() == expected
    for netinstall in (False, True):
        iso, signature = tmp_path / names[netinstall], tmp_path / f"{names[netinstall]}.asc"
        assert remote.download(storage, f"{tree}/{iso.name}", iso)
        assert remote.download(storage, f"{tree}/{signature.name}", signature)
        assert signed_by(signer.public_key(), signer.key, iso, signature)
    # downloaded with their signatures, as in the output directory of xcraft publish --output
    out = tmp_path / "out"
    publisher.materialize(storage, out, {f"{publisher.ISO_DIR}/{f}": s for f, s in selected.items()}, publisher.ISO_DIR)
    for netinstall in (False, True):
        assert sha256_of(out / publisher.ISO_DIR / names[netinstall]) == sha256_of(images[netinstall])
        assert (out / publisher.ISO_DIR / f"{names[netinstall]}.asc").exists()
    # not when one of them is missing
    assert not pushed_isos(replace(project, platform="linux/amd64"), storage, signer=signer)


def should_publish_the_inputs_of_netinstall_isos_without_the_others(root: Path, tmp_path: Path) -> None:
    project = Project.find()
    signer = release_signer(project)
    assert signer
    image = tmp_path / "test.iso"
    image.write_bytes(secrets.token_bytes(2048))
    snapshot = tmp_path / "snapshot"
    netinstall = snapshot / "iso" / iso_name(project, netinstall=True, signer=signer)
    netinstall.parent.mkdir(parents=True)
    shutil.copy2(image, netinstall)
    storage = project.config.remote["main"]
    project.config.publish.stage = f"netinstall-{secrets.token_hex(4)}"
    upload.Uploader(project, storage, signer, build=False).upload_isos(
        snapshot, "netinstall", iso_inputs(project, signer=signer)
    )()
    inputs = upload.inputs_tree(f"isos/9.0/{project.config.publish.stage}/latest")
    assert trees.download_tree(storage, inputs, tmp_path / "inputs")
    # of the ISO published only
    keys = upload.SnapshotInputs.model_validate_json((tmp_path / "inputs" / upload.INPUTS).read_bytes()).keys
    assert keys == {f"{ARCH}/netinstall": iso_inputs(project, signer=signer)[f"{ARCH}/netinstall"]}
    # of dev mode, whose ISOs keep the signatures of the builds: not republished as those of final mode
    full = snapshot / "iso" / iso_name(project, netinstall=False, signer=signer)
    shutil.copy2(image, full)
    upload.Uploader(project, storage, signer, build=False, dev=True).upload_isos(
        snapshot, "dev", iso_inputs(project, signer=signer, dev="pr7")
    )()
    final = upload.Uploader(project, storage, signer, build=False)
    assert not final.republish([project], only="isos", isos=[project])


def should_number_iso_snapshots_by_stage(root: Path, tmp_path: Path) -> None:
    project = Project.find()
    storage = project.config.remote["main"]
    signer = release_signer(project)
    assert signer
    isos = tmp_path / "iso" / ARCH
    isos.mkdir(parents=True)
    image = isos / "install.iso"
    stages = [f"{STAGE}-incoming", f"{STAGE}-testing"]
    project.config.publish.stage = stages[0]
    day = upload.Uploader(project, storage, signer, build=False).snapshot_name()
    for stage in stages:
        project.config.publish.stage = stage
        assert upload.Uploader(project, storage, signer, build=False).snapshot_name() == day
        image.write_text(stage)
        upload.Uploader(project, storage, signer, build=False).upload_isos(tmp_path, day, {})()
        assert upload.Uploader(project, storage, signer, build=False).snapshot_name() == f"{day}.2"
    for stage in stages:
        for name in (day, "latest"):
            prefix = f"isos/9.0/{stage}/{name}"
            assert trees.download_tree(storage, prefix, tmp_path / stage / name)
            assert (tmp_path / stage / name / ARCH / "install.iso").read_text() == stage


def should_make_a_snapshot_the_latest_one_only_once_all_are_published(root: Path, tmp_path: Path) -> None:
    project = Project.find()
    storage = project.config.remote["main"]
    signer = release_signer(project)
    assert signer
    project.config.publish.stage = f"{STAGE}-two-steps"
    isos = tmp_path / "iso" / ARCH
    isos.mkdir(parents=True)
    image = isos / "install.iso"
    image.write_text("first")
    upload.Uploader(project, storage, signer, build=False).upload_isos(tmp_path, "first", {})()
    latest = f"isos/9.0/{project.config.publish.stage}/latest"
    # the next one, published, but not the latest one yet, like when the publication of another kind fails
    image.write_text("second")
    make_latest = upload.Uploader(project, storage, signer, build=False).upload_isos(tmp_path, "second", {})
    assert trees.download_tree(storage, f"isos/9.0/{project.config.publish.stage}/second", tmp_path / "second")
    assert (tmp_path / "second" / ARCH / "install.iso").read_text() == "second"
    assert trees.download_tree(storage, latest, tmp_path / "before")
    assert (tmp_path / "before" / ARCH / "install.iso").read_text() == "first"
    make_latest()
    assert trees.download_tree(storage, latest, tmp_path / "after")
    assert (tmp_path / "after" / ARCH / "install.iso").read_text() == "second"


def should_not_reuse_snapshot_names_taken_by_another_signer(root: Path) -> None:
    project = Project.find()
    project.config.publish.stage = f"snapshot-name-{secrets.token_hex(4)}"
    storage = project.config.remote["dev"]
    signer = release_signer(project)
    assert signer
    assert not storage.trusted_keys
    day = upload.Uploader(project, storage, signer, build=False).snapshot_name()
    prefix = f"isos/9.0/{project.config.publish.stage}/{day}"
    trees.write_manifest(storage, prefix, {}, signer=signer)
    assert not trees.tree_exists(storage, prefix)
    assert upload.Uploader(project, storage, signer, build=False).snapshot_name() == f"{day}.2"


def should_unpublish_a_single_snapshot_even_damaged(root: Path, tmp_path: Path) -> None:
    storage, stage = Project.find().config.remote["dev"], f"damaged-{secrets.token_hex(4)}"
    (content := tmp_path / "content").write_text("not a manifest")
    # a publication interrupted: its manifest damaged, and its ISOs without one
    damaged = [f"repos/9.0/{stage}/2026-12-26/{f}" for f in (trees.MANIFEST, f"base/{ARCH}/a.rpm")]
    damaged.append(f"isos/9.0/{stage}/2026-12-26/a.iso")
    others = [f"repos/9.0/{stage}/{s}/{trees.MANIFEST}" for s in ("2026-12-23", "2026-12-26.2", "latest")]
    for path in [*damaged, *others]:
        remote.upload(storage, path, content)

    def stored() -> set[str]:
        return {f"{k}/9.0/{stage}/{f}" for k in ("repos", "isos") for f in remote.listing(storage, f"{k}/9.0/{stage}/")}

    # the latest one is the stage's
    code, output = xcraft("unpublish", "--stage", stage, "--snapshot", "2026-12-26", "--snapshot", "latest")
    assert code == 2, output
    assert stored() == {*damaged, *others}
    code, output = xcraft("unpublish", "--stage", stage, "--snapshot", "2026-12-26")
    assert code == 0, output
    assert f"removed 3 files of the snapshot 2026-12-26 of {stage}" in " ".join(output.split())
    assert stored() == set(others)
    output = " ".join(xcraft("unpublish", "--stage", stage, "--snapshot", "2026-12-26")[1].split())
    assert f"no snapshot 2026-12-26 of {stage} to remove" in output
    assert xcraft("unpublish", "--stage", stage)[0] == 0
    assert not stored()


@needs_gpg
def should_publish_pull_requests_to_a_stage_of_their_own(
    root: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # master's builds in the main bucket, signed by the key of [sign], CI's
    assert xcraft("build")[0] == 0
    commit_base(root, fetched=True)
    code, output = xcraft("push", "builds", "--to", "main")
    assert code == 0, output
    ci = key_signer(Project.find())
    assert ci
    # a pull request changing with-deps, built again by each of its runs, numbered by them
    git(root, "checkout", "-qb", "feature")
    edit(root, "changed", name="with-deps")
    monkeypatch.setenv("XCRAFT_DEV_COUNTER", "7")
    stage = f"pr7-{STAGE}"
    with caplog.at_level(logging.DEBUG, logger="xcraft"):
        code, output = xcraft(
            "publish", "repos", "--to", "dev", "--stage", stage, "--dev", "pr7", "--summary", str(tmp_path / "summary")
        )
    assert code == 0, output
    developer = dev_signer(Project.find())  # the key of the pull request, made by the publication
    assert developer
    dev = Project.find().config.remote["dev"]
    latest = f"repos/9.0/{stage}/latest"
    manifest = trees.read_manifest(dev, latest, trusted=developer)
    ours = sorted(f for f in manifest if f.startswith(f"base/{ARCH}/") and f.endswith(".noarch.rpm"))
    assert ours == [
        f"base/{ARCH}/trivial-1.0-1+b1.xcpng8.99.noarch.rpm",
        f"base/{ARCH}/with-deps-1.0-1+b2~7.pr7.xcpng8.99.noarch.rpm",
    ]
    # master's build copied from the main bucket, server-side, keeping CI's signature, whose key the stage has: listed
    # with the metadata of its build, without downloading it
    assert any(
        m.startswith(f"copying s3://xcraft/.xcraft/builds/{ci.key}/") and f"s3://xcraft-dev/repos/9.0/{stage}/" in m
        for m in caplog.messages
    )
    snapshot = root / ".xcraft/publish"
    assert not (snapshot / ours[0]).exists()
    listed = repodata.read(snapshot / f"base/{ARCH}") or {}
    assert sorted(repodata.location(e) for e in listed.values() if "trivial" in repodata.location(e)) == [
        Path(ours[0]).name
    ]
    assert remote.download(dev, f"{latest}/{ours[0]}", snapshot / ours[0])
    check_signatures(Project.find(), snapshot, [ours[0]], what="master's", public_key=ci.public_key())
    check_signatures(Project.find(), snapshot, [ours[1]], what="the pull request's", public_key=developer.public_key())
    assert {"RPM-GPG-KEY", f"RPM-GPG-KEY-{ci.key}"} <= set(manifest)
    # the repository of the snapshot for the hosts, trusting all the signers of its packages
    day = re.search(rf"published repos/9.0/{stage}/(\S+), and as", output)
    assert day, output
    tree = f"{dev.url.rstrip('/')}/repos/9.0/{stage}/{day[1]}"
    repo = (snapshot / f"xcraft-{stage}-{ARCH}.repo").read_text()
    assert repo.startswith(f"[xcraft-{stage}-{day[1]}]\n")
    assert f"baseurl={tree}/base/{ARCH}/\n" in repo
    assert f"gpgkey={tree}/RPM-GPG-KEY {tree}/RPM-GPG-KEY-{ci.key}" in repo
    assert f"xcraft-{stage}-{ARCH}.repo" in manifest
    # where it is, how to use it, and the files of the development builds, by source package
    summary = (tmp_path / "summary").read_text()
    assert "latest" not in summary
    assert f"dnf config-manager --add-repo {tree}/xcraft-{stage}-{ARCH}.repo\n" in summary
    name = "with-deps-1.0-1+b2~7.pr7.xcpng8.99"
    assert (
        f"- with-deps\n  - [{name}.noarch.rpm]({tree}/base/{ARCH}/{quote(name)}.noarch.rpm)\n"
        f"  - [{name}.src.rpm]({tree}/base/Source/{quote(name)}.src.rpm)\n"
    ) in summary
    assert "- trivial" not in summary  # master's
    # its contents, which the checkout is compared with: its development build, final in the checkout
    assert "contents.json" in manifest
    code, output = xcraft("contents", "--diff-stage", f"dev@{stage}")
    assert code == 0, output
    assert "  ~ with-deps 1.0-1+b2~7.pr7.xcpng8.99 → 1.0-1+b2.xcpng8.99" in output.splitlines()
    assert xcraft("contents", "--diff-stage", f"dev@{stage}/no-such-snapshot")[0] == 1
    # the development builds are files of the stage only
    assert not remote.listing(dev, f".xcraft/builds/{developer.key}/")
    # removed with the pull request
    code, output = xcraft("unpublish", "--stage", stage)
    assert code == 0, output
    assert not remote.listing(dev, f"repos/9.0/{stage}/")
    assert not remote.listing(dev, f".xcraft/inputs/repos/9.0/{stage}/")
    assert xcraft("unpublish", "--stage", stage)[1].endswith(f"no stage {stage} to remove\n")


@needs_gpg
def should_sign_upstream_packages_once_in_final_mode(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = f"signed-{secrets.token_hex(4)}"
    # an upstream package for the hosts, and an extra one, unsigned
    extra = TOYS / ARCH / f"toyarch-1-1.{os.uname().machine}.rpm"  # installable on the platform
    (root / "xcraft.toml").write_text(
        f'{REMOTE}extra = ["bc"]\n'
        f'[extra_upstream.toyarch-new]\nurl = "{extra.as_uri()}"\nsha256 = "{sha256_of(extra)}"\n'
    )
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    signer = key_signer(Project.find())  # of [sign]
    assert signer
    storage = Project.find().config.remote["main"]
    # all the packages of the hosts signed by its key, the upstream ones too
    latest = f"repos/9.0/{stage}/latest"
    binaries = [f for f in trees.read_manifest(storage, latest, trusted=signer) if f.startswith(f"base/{ARCH}/")]
    upstream = [f for f in binaries if f.endswith(".rpm") and not Path(f).name.startswith(("trivial-", "with-deps-"))]
    assert f"base/{ARCH}/{extra.name}" in upstream
    for f in upstream:
        assert remote.download(storage, f"{latest}/{f}", tmp_path / f)
    check_signatures(Project.find(), tmp_path, upstream, what="upstream", public_key=signer.public_key())
    copies = remote.listing(storage, f".xcraft/upstream-signed/{signer.key}/{ARCH}/")
    assert any(f.endswith(".rpm") for f in copies)
    # signed once: another snapshot copies them, even without the cache, with the source packages their metadata say,
    # rather than those of the repositories, which may have dropped them
    shutil.rmtree(root / ".xcraft/cache/upstream-signed", ignore_errors=True)  # signed here, or by another test
    spec = root / "base/trivial/trivial.spec"
    spec.write_text(spec.read_text().replace('echo "hello"', 'echo "hello, signed upstream"'))

    def dropped(project: Project, names: list[str]) -> dict[str, str]:
        if names:
            msg = f"no source package for: {', '.join(names)}"
            raise BuildError(msg)
        return {}

    with monkeypatch.context() as patch:
        patch.setattr("xcraft.distribution.publish._srpm_names", dropped)
        code, output = xcraft("publish", "repos", "--to", "main", "--stage", stage)
    assert code == 0, output
    assert not (root / ".xcraft/cache/upstream-signed").exists()  # none signed again
    assert remote.listing(storage, f".xcraft/upstream-signed/{signer.key}/{ARCH}/") == copies
    # their metadata signed by the key, as the bucket is not: another signature is refused
    signature = f".xcraft/upstream-signed/{signer.key}/{ARCH}/repodata/repomd.xml.asc"
    assert remote.download(storage, signature, tmp_path / "repomd.xml.asc")
    repomd = signature.removesuffix(".asc")
    assert remote.download(storage, repomd, tmp_path / "repomd.xml")
    (tmp_path / "other").write_text("other")
    remote.upload(storage, signature, signer.sign_file(tmp_path / "other"))
    try:
        with pytest.raises(upstream_copy.UpstreamError, match=f"is not signed by {signer.key}"):
            upstream_signed.read(Project.find(), storage, signer, tmp_path / "read")
        # and the SHA-256 of their files, which the signature covers, all there
        without = tmp_path / "without.xml"
        without.write_text((tmp_path / "repomd.xml").read_text().replace('checksum type="sha256"', 'checksum type="x"'))
        remote.upload(storage, repomd, without)
        remote.upload(storage, signature, signer.sign_file(without))
        with pytest.raises(upstream_copy.UpstreamError, match="metadata not matching its repomd"):
            upstream_signed.read(Project.find(), storage, signer, tmp_path / "without")
    finally:
        remote.upload(storage, repomd, tmp_path / "repomd.xml")
        remote.upload(storage, signature, tmp_path / "repomd.xml.asc")
    # one the storage lost is signed again, for a stage whose latest snapshot has no copy of it
    lost = next(f for f in copies if f.endswith(f"/{extra.name}"))
    remote.delete(storage, [f".xcraft/upstream-signed/{signer.key}/{ARCH}/{lost}"])
    code, output = xcraft("publish", "repos", "--to", "main", "--stage", f"{stage}-other")
    assert code == 0, output
    assert lost in remote.listing(storage, f".xcraft/upstream-signed/{signer.key}/{ARCH}/")


def should_refuse_the_withdrawals_of_published_packages() -> None:
    # packages by SHA-256, of their build/name-evr.arch, the same build when of the same header, whatever signs them
    def packages(*packages: str) -> dict[str, repodata.Entry]:
        found = {}
        for package in packages:
            build, _, nevra = package.rpartition("/")
            nevr, arch = nevra.rsplit(".", 1)
            name, version, release = nevr.rsplit("-", 2)
            epoch, _, version = version.rpartition(":")
            evr = f'<version epoch="{epoch or 0}" ver="{version}" rel="{release}"/>'
            found[f"{build}/{nevra}"] = (f"<package><name>{name}</name><arch>{arch}</arch>{evr}</package>", "", build)
        return found

    def same(_: str, previous: repodata.Entry, current: repodata.Entry) -> bool:
        return previous[2].removeprefix("resigned") == current[2].removeprefix("resigned")

    def check(previous: list[str], current: list[str]) -> None:
        upload.check_versions(
            {"base/x86_64": packages(*previous)}, {"base/x86_64": packages(*current)}, "latest", same, "allowed"
        )

    # kept: upgraded, by the numbers of the builds too, the same builds, signed again or not, removed, or the older
    # versions of a cumulative stage
    check(["a-1-1.x86_64", "b-1-1.noarch", "c-1-1.x86_64", "d-1-1.src"], ["a-1-2.x86_64", "b-1-1.noarch"])
    check(["a-1-1.x86_64", "a-1-2.x86_64"], ["a-1-2.x86_64"])
    check(["a-1-1+b9.xcpng8.99.x86_64"], ["a-1-1+b10.xcpng8.99.x86_64"])
    check(["a-1-1.x86_64"], ["resigned/a-1-1.x86_64"])
    # equal as rpm compares them, like a version of more zeros
    check(["a-1.0-1.x86_64"], ["a-1.00-1.x86_64"])
    # of other architectures: another package for the hosts
    check(["a-2-1.aarch64"], ["a-1-1.x86_64"])
    # withdrawn: by a lower version, as rpm orders them, noarch or not, of a lower epoch, build or dist tag
    with pytest.raises(
        BuildError, match=r"of latest: it has lower versions than a-1-2\.x86_64, b-1-2\.noarch\. allowed"
    ):
        check(["a-1-2.x86_64", "b-1-2.noarch"], ["a-1-1.x86_64", "b-1-1.x86_64"])
    with pytest.raises(BuildError, match=r"lower versions than a-1:1-1\.x86_64\. "):
        check(["a-1:1-1.x86_64"], ["a-2-1.x86_64"])
    with pytest.raises(BuildError, match=r"lower versions than a-1-1\+b10\.xcpng8\.99\.noarch\. "):
        check(["a-1-1+b10.xcpng8.99.noarch"], ["a-1-1+b9.xcpng8.99.noarch"])
    with pytest.raises(BuildError, match=r"lower versions than a-1-1\.xcpng9\.x86_64\. "):
        check(["a-1-1.xcpng9.x86_64"], ["a-1-1.xcpng8.99.x86_64"])
    # or by another build of a version, as rpm compares them, rebuilt or not signed by the same key
    with pytest.raises(BuildError, match=r"it has other builds of a-1-1\.x86_64, so one number is given to two builds"):
        check(["a-1-1.x86_64"], ["other/a-1-1.x86_64"])
    with pytest.raises(BuildError, match=r"other builds of a-1\.0-1\.noarch, so"):
        check(["a-1.0-1.noarch"], ["other/a-1.00-1.x86_64"])


def should_accept_only_upstream_entries_of_their_pinned_versions() -> None:
    # forged metadata of the unsigned upstream copy, for a package of the pinned SHA-256
    def entry(version: str, location: str) -> repodata.Entry:
        return (f'<package><name>bc</name><arch>x86_64</arch>{version}<location href="{location}"/></package>', "", "")

    pins = {
        "bc": Pin(evr="1.07.1-11.el10", arch="x86_64", sha256="0" * 64, source="bc"),
        "dbus": Pin(evr="1:1.14.10-5.el10", arch="x86_64", sha256="1" * 64, source="dbus"),
    }
    pinned_version = '<version epoch="0" ver="1.07.1" rel="11.el10"/>'
    assert publisher.as_pinned(pins, "bc", entry(pinned_version, "bc-1.07.1-11.el10.x86_64.rpm"))
    signed = f"{'a' * 64}/bc-1.07.1-11.el10.x86_64.rpm"  # in the directory of the SHA-256 of its original
    assert publisher.as_pinned(pins, "bc", entry(pinned_version, signed))
    assert not publisher.as_pinned(pins, "bc", entry(pinned_version, "../other/bc-1.07.1-11.el10.x86_64.rpm"))
    assert not publisher.as_pinned(pins, "bc", entry(pinned_version, "bc-1.06-1.el10.x86_64.rpm"))
    assert not publisher.as_pinned(
        pins, "bc", entry('<version epoch="0" ver="1.06" rel="1.el10"/>', "bc-1.07.1-11.el10.x86_64.rpm")
    )
    assert not publisher.as_pinned(
        pins, "bc", entry('<version epoch="1" ver="1.07.1" rel="11.el10"/>', "bc-1.07.1-11.el10.x86_64.rpm")
    )
    dbus = entry('<version epoch="1" ver="1.14.10" rel="5.el10"/>', "dbus-1.14.10-5.el10.x86_64.rpm")
    assert publisher.as_pinned(pins, "dbus", (dbus[0].replace("<name>bc", "<name>dbus"), "", ""))
