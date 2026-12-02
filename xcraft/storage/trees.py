"""The signed trees of the remote storage: a directory with its manifest, signed by a trusted key, see
docs/remote-storage-security-design.md.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from pydantic import BaseModel, field_validator

from xcraft.display import Transfer, TreeProgress
from xcraft.process import log, sha256_of, thread_pool
from xcraft.project import INTERNAL
from xcraft.signing import Signer, SigningError, dev_signer, primary_fingerprints, valid_signers
from xcraft.storage import remote

if TYPE_CHECKING:
    from collections.abc import Callable

    from xcraft.project import Project, Remote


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
        msg = f"the manifest of {prefix} names the generation {root}, which does not match its files"
        raise ValueError(msg)
    return root, TreeManifest(files=files).files, {e[3]: int(e[2]) for e in entries if e and e[2]}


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


remote.on_write.append(_forget)


def forget() -> None:
    """Forget the manifests and keys read in the storages, and which storages the checkout uses, for a new command."""
    remote.forget()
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
                if remote.download(storage, f"{KEYS}/{fingerprint}.asc", key) and primary_fingerprints(
                    signer.gpg("--with-colons", "--show-keys", str(key))
                ) == [fingerprint]:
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
    """
    if text is None and (storage.url, prefix) not in _manifests:
        with tempfile.TemporaryDirectory(prefix="xcraft-manifest-") as tmp:
            found = remote.download(storage, f"{prefix}/{MANIFEST}", manifest := Path(tmp) / MANIFEST)
            _manifests[storage.url, prefix] = manifest.read_bytes() if found else None
    if (text := _manifests[storage.url, prefix] if text is None else text) is None:
        return None
    keys = [k for fingerprint in storage.trusted_keys if (k := public_key(storage, fingerprint))]
    if not (verified := verified_manifest(prefix, text, [*keys, *([trusted.public_key()] if trusted else [])])):
        log.warning("ignoring invalid remote tree %s", prefix)
        return None
    root, files, _sizes[storage.url, prefix], signers = verified
    return (root, files, signers & fingerprints) if signers & fingerprints else None


def verified_manifest(
    prefix: str, text: bytes, keys: list[str]
) -> tuple[str, dict[str, str], dict[str, int], frozenset[str]] | None:
    """Return the directory of the files of the MANIFEST `text` of `prefix`, those files, their sizes it has, and the
    fingerprints of the public `keys` signing it, or None when it is invalid.

    Only the text gpg verified is read, not what may be around its signed part.
    """
    with tempfile.TemporaryDirectory(prefix="xcraft-manifest-") as tmp:
        work = Path(tmp)
        manifest, payload = work / MANIFEST, work / "payload"
        manifest.write_bytes(text)
        keyring = work / "keys"
        keyring.mkdir(mode=0o700)
        verifier = Signer(key="", gnupghome=keyring)
        (work / "keys.asc").write_text("\n".join(keys))
        try:
            if keys:
                verifier.gpg("--import", str(work / "keys.asc"))
            status = verifier.gpg("--status-fd", "1", "--output", str(payload), "--decrypt", str(manifest))
            root, files, sizes = _parse(prefix, payload.read_text())
        except (SigningError, ValueError):
            return None
    return root, files, sizes, frozenset(valid_signers(status))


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
        if not remote.download(storage, f"{prefix}/{MANIFEST}", manifest := Path(tmp) / MANIFEST):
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


def tree_exists(storage: Remote, prefix: str, *, trusted: Signer | None = None, signer: str | None = None) -> bool:
    """Return whether the storage has the tree `prefix`, signed by `signer`, with one, from its manifest only."""
    return _manifest(storage, prefix, trusted, signer) is not None


def tree_complete(storage: Remote, prefix: str, *, trusted: Signer | None = None, signer: str | None = None) -> bool:
    """Return whether the storage has the tree `prefix`, signed by `signer`, with one, and all its files, whose contents
    are not checked.
    """
    found = _manifest(storage, prefix, trusted, signer)
    return found is not None and all(remote.exists(storage, f"{found[0]}/{name}") for name in found[1])


def _own(project: Project) -> Signer | None:
    """Return the key of the command, or else the developer's, whose trees are trusted too."""
    return project.signer or dev_signer(project)


def _first[T](project: Project, attempt: Callable[[Remote], T]) -> T | None:
    """Return the first result of `attempt` on main, dev, then the private storage, that is not empty, or else raise
    the error of one, if any.
    """
    error = None
    for storage in remote.storages(project):
        try:
            if result := attempt(storage):
                return result
        except remote.RemoteError as e:
            error = e
    if error:
        raise error
    return None


def tree_available(project: Project, prefix: str, fingerprint: str | None = None) -> bool:
    """Return whether main, dev, or else the private storage, has the trusted tree `prefix`, signed by `fingerprint`,
    with one, and all its files, see tree_complete().
    """
    trusted = _own(project)
    return bool(_first(project, lambda s: tree_complete(s, prefix, trusted=trusted, signer=fingerprint)))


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
    transfer: Transfer | None = None,
    shown_as: str | None = None,
    keep: bool = False,
) -> bool:
    """Download the tree `prefix`, signed by `signer`, with one, as the new directory `dest`, and return whether the
    storage has it: shown by `transfer`, as a whole, as `shown_as` or else its prefix, if given, see
    display.transfers(), or else given to `on_line`. With `keep`, its MANIFEST is kept in it too.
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
        shown = (
            transfer(shown_as or prefix, _total(storage, prefix, list(manifest)) or 0)
            if transfer
            else contextlib.nullcontext(None)
        )
        with shown as moved:

            def fetch(name: str, digest: str) -> None:
                report = _moved(moved) if moved else progress.report(name)
                found = remote.download(storage, f"{root}/{name}", tree / name, report=report)
                if not found or sha256_of(tree / name) != digest:
                    msg = f"{root}/{name} is missing or corrupted in the storage"
                    raise remote.RemoteError(msg)
                progress.done(name)

            with thread_pool(remote.REQUESTS) as pool:
                list(pool.map(fetch, manifest, manifest.values()))
        if keep and (text := manifest_bytes(storage, prefix)):
            (tree / MANIFEST).write_bytes(text)
        try:
            tree.rename(dest)
        except OSError:
            if not dest.is_dir():  # but made meanwhile by another command, from the same tree
                raise
    return True


def _moved(moved: Callable[[int], None]) -> Callable[[int, int, int], None]:
    """Return the ``urlretrieve`` report hook of a file giving `moved` the bytes downloaded since its last call."""
    seen = 0

    def report(blocks: int, block_size: int, total: int) -> None:
        nonlocal seen
        now = min(blocks * block_size, total) if total > 0 else blocks * block_size
        moved(now - seen)
        seen = now

    return report


def fetch_tree(
    project: Project,
    prefix: str,
    dest: Path,
    on_line: Callable[[str], None] = lambda _: None,
    fingerprint: str | None = None,
    *,
    transfer: Transfer | None = None,
    shown_as: str | None = None,
    keep: bool = False,
) -> bool:
    """Download the trusted tree `prefix`, signed by `fingerprint`, with one, from main, dev, or else the private
    storage, as `dest`, its manifest checked before its files, and return whether one has it: shown by `transfer`, if
    given, and with its manifest, with `keep`, see download_tree().
    """
    trusted = _own(project)
    return bool(
        _first(
            project,
            lambda s: download_tree(
                s,
                prefix,
                dest,
                on_line,
                trusted=trusted,
                signer=fingerprint,
                transfer=transfer,
                shown_as=shown_as,
                keep=keep,
            ),
        )
    )


def tree_size(project: Project, prefix: str, fingerprint: str | None = None) -> int | None:
    """Return the size of the files of the trusted tree `prefix`, signed by `fingerprint`, with one, in main, dev, or
    else the private storage, from its manifest, or None when none has it: 0 when its manifest has not their sizes.
    """

    def found(storage: Remote) -> tuple[int] | None:  # a tuple, true with a size of 0 too, for _first()
        if (manifest := _manifest(storage, prefix, _own(project), fingerprint)) is None:
            return None
        return (_total(storage, prefix, list(manifest[1])) or 0,)

    return size[0] if (size := _first(project, found)) else None


def update_tree(
    project: Project,
    prefix: str,
    dest: Path,
    wanted: Callable[[str, str], bool],
    on_line: Callable[[str], None] = lambda _: None,
) -> int | None:
    """Download into the directory `dest`, remote.MANY at once, the files of the trusted tree `prefix`, from main or
    dev, that `wanted` takes, by path and SHA-256, and return how many were skipped, those missing, corrupted or failing
    to download, or None when no storage has it. Each file is checked against the signed manifest, then renamed into
    `dest`.
    """
    found = _first(project, lambda s: (s, m) if (m := _manifest(s, prefix, _own(project))) is not None else None)
    if found is None:
        return None
    storage, (root, manifest) = found
    dest.mkdir(parents=True, exist_ok=True)
    # next to it, to rename them there
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=f".{dest.name}-") as tmp:
        names = [name for name, digest in manifest.items() if wanted(name, digest)]
        progress = TreeProgress(on_line, len(names), _total(storage, prefix, names))

        def fetch(name: str) -> bool:
            part = Path(tmp) / name
            try:
                found = remote.download(storage, f"{root}/{name}", part, report=progress.report(name))
            except remote.RemoteError as e:  # one of many, which the others need not wait for
                log.warning("cannot download %s/%s, skipped: %s", prefix, name, e)
                return False
            finally:
                progress.done(name)
            if not found or sha256_of(part) != manifest[name]:
                return False
            (dest / name).parent.mkdir(parents=True, exist_ok=True)
            part.rename(dest / name)
            return True

        with thread_pool(remote.MANY) as pool:
            return list(pool.map(fetch, names)).count(False)


def required_signer(signer: Signer | None) -> Signer:
    """Return `signer`, which the uploads need to sign the manifests of their trees."""
    if signer is None:
        msg = "no key to sign uploads: run xcraft key create, configure [sign], or use --key"
        raise remote.RemoteError(msg)
    return signer


def signed_manifest(root: str, files: dict[str, str], signer: Signer, sizes: dict[str, int] | None = None) -> bytes:
    """Return the MANIFEST of `files`, in `root`, with the `sizes` of those given, signed by `signer`."""
    TreeManifest(files=files)
    with tempfile.TemporaryDirectory(prefix="xcraft-sign-") as tmp:
        payload, file = Path(tmp) / "payload", Path(tmp) / MANIFEST
        payload.write_text(manifest_text(root, files, sizes))
        signer.clearsign(payload, file)
        return file.read_bytes()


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
    with tempfile.TemporaryDirectory(prefix="xcraft-sign-") as tmp:
        work = Path(tmp)
        (file := work / MANIFEST).write_bytes(signed_manifest(root or prefix, manifest, signer, sizes))
        key = work / "key.asc"
        key.write_text(signer.public_key())
        remote.upload(storage, f"{KEYS}/{signer.key}.asc", key)
        remote.upload(storage, f"{prefix}/{MANIFEST}", file)
        _manifests[storage.url, prefix] = file.read_bytes()  # rather than downloaded again


def upload_tree(
    storage: Remote,
    prefix: str,
    src: Path,
    names: list[str],
    *,
    signer: Signer | None,
    transfer: Transfer | None = None,
    shown_as: str | None = None,
) -> dict[str, str]:
    """Upload the entries `names` of the directory `src` as the tree `prefix`, made once, in its generation of their
    files, and return their SHA-256: see MANIFEST. Shown by `transfer`, as a whole, as `shown_as` or else its prefix,
    if given, see display.transfers().
    """
    required_signer(signer)
    files = sorted(f for name in names for f in [src / name, *(src / name).rglob("*")] if f.is_file())
    manifest = {f.relative_to(src).as_posix(): sha256_of(f) for f in files}
    root = generation(prefix, manifest)
    sizes = {name: (src / name).stat().st_size for name in manifest}
    shown = transfer(shown_as or prefix, sum(sizes.values())) if transfer else contextlib.nullcontext(None)
    with shown as moved:
        _written_whole(storage, prefix, {f"{root}/{name}": src / name for name in manifest}, moved)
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
    _written_whole(storage, prefix, {f"{root}/{name}": remote.Located(source, f"{root}/{name}") for name in files})
    remote.transfer(storage, {key: remote.Located(source, key)})
    remote.transfer(storage, {f"{prefix}/{MANIFEST}": remote.Located(source, f"{prefix}/{MANIFEST}")})
    return True


def _written_whole(
    storage: Remote,
    prefix: str,
    files: dict[str, Path | remote.Located],
    moved: Callable[[int], None] | None = None,
) -> None:
    """Write the `files` of the tree `prefix`, before its manifest, or none: those written are deleted when one fails,
    unless the tree has its manifest, written meanwhile with the same files by another command, for no part of a tree
    to stay in the storage, broken, or orphan; with a warning when they cannot be. The bytes uploaded are given to
    `moved`, if any.
    """
    try:
        remote.transfer(storage, files, moved=moved)
    except BaseException:  # interrupted too
        try:
            if not remote.exists(storage, f"{prefix}/{MANIFEST}"):
                remote.delete(storage, list(files))
        except (remote.RemoteError, OSError) as e:  # like the write, when the disk of the storage is full
            log.warning("%s may stay in the storage, without their tree: %s", ", ".join(sorted(files)), e)
        raise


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
