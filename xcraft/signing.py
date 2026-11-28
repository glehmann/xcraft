"""Signing our packages, with the host's gpg, which rpmsign uses from a container, see xcraft.buildenv.rpmsign.

The key never gets near the builds, which run the specs' code: only the host's
gpg uses it, so it can be in an HSM, through gpg. Each build is signed once made,
by the key of the command, see build_signer(): in dev mode, the developer's own
key, which xcraft makes in its own keyring, without passphrase, when there is
none: it is only for test hosts, and trusted by nobody.
"""

from __future__ import annotations

import getpass
import hashlib
import os
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from xcraft import process
from xcraft.display import console
from xcraft.project import fingerprint, write_atomically

if TYPE_CHECKING:
    from xcraft.project import Project


KEY_FILE = "RPM-GPG-KEY"
"""The public key of the signer of a build, in it, and of a snapshot, in it."""


def signer_key_file(fingerprint: str) -> str:
    """Return the name of the file of the public key `fingerprint` of a signer of the packages of a snapshot, next to
    its key, KEY_FILE: a file by key, as older versions of rpm import only the first key of a file.
    """
    return f"{KEY_FILE}-{fingerprint}"


class SigningError(RuntimeError):
    """Raised when packages cannot be signed."""


@dataclass
class Signer:
    """A gpg key to sign packages and repository metadata with."""

    key: str
    """Fingerprint of the key."""
    gnupghome: Path | None = None
    """The keyring, gpg's default one when not given."""

    def gpg(self, *args: str) -> str:
        """Run gpg in the keyring, and return its output."""
        try:
            return process.run(["gpg", "--batch", *args], capture=True, env=self.env()).stdout
        except subprocess.CalledProcessError as e:
            msg = f"gpg {' '.join(args)}: {e.stderr.strip()}"
            raise SigningError(msg) from e

    def public_key(self) -> str:
        """Return the public key, armored."""
        if not (key := self.gpg("--armor", "--export", self.key)):
            msg = f"no key {self.key} in the keyring"
            raise SigningError(msg)
        return key

    def env(self) -> dict[str, str]:
        """Return the environment of gpg, in the keyring."""
        return {**os.environ, **({"GNUPGHOME": str(self.gnupghome)} if self.gnupghome else {})}

    def clearsign(self, file: Path, signed: Path) -> None:
        """Write `file` signed in clear, as `signed`: its text, then its armored signature."""
        signed.unlink(missing_ok=True)
        self.gpg("--local-user", self.key, "--clearsign", "--output", str(signed), str(file))

    def sign_file(self, file: Path) -> Path:
        """Write the armored detached signature of `file`, as ``<file>.asc``, and return it."""
        signature = file.with_name(f"{file.name}.asc")
        signature.unlink(missing_ok=True)
        self.gpg("--local-user", self.key, "--armor", "--detach-sign", "--output", str(signature), str(file))
        return signature


def signed_by(public_key: str, fingerprint: str, file: Path, signature: Path) -> bool:
    """Return whether `signature` is a valid detached signature of `file` by the key `fingerprint`, of `public_key`,
    checked in a keyring of its own, with that key only.
    """
    with tempfile.TemporaryDirectory(prefix="xcraft-verify-") as tmp:
        keyring = Path(tmp) / "keys"
        keyring.mkdir(mode=0o700)
        (Path(tmp) / "key.asc").write_text(public_key)
        verifier = Signer(key="", gnupghome=keyring)
        try:
            verifier.gpg("--import", str(Path(tmp) / "key.asc"))
            status = verifier.gpg("--status-fd", "1", "--verify", str(signature), str(file))
        except SigningError:
            return False
    return any(
        fingerprint.upper() in (line.split()[2], line.split()[-1])  # the signing key, then the primary one
        for line in status.splitlines()
        if line.startswith("[GNUPG:] VALIDSIG ")
    )


def release_signer(project: Project) -> Signer | None:
    """Return the signer of the published packages, from the configuration, if any."""
    if not (sign := project.config.sign):
        return None
    return Signer(key=sign.key, gnupghome=Path(sign.gnupghome).expanduser() if sign.gnupghome else None)


def dev_keyring(project: Project) -> Path:
    """Return the keyring of the developer's key for development builds."""
    return project.state / "key"


_dev_keyrings: set[Path] = set()
"""The keyrings of the developer's keys of the command, whose gpg agents it stops at its end, see stop_agents()."""


def stop_agents() -> None:
    """Stop the gpg agents of the keyrings of the developer's keys the command used, which gpg starts and leaves
    running otherwise: one for each checkout, and for each project of the tests. Their keys have no passphrase to
    keep.
    """
    if shutil.which("gpgconf"):
        for keyring in _dev_keyrings:
            process.run(["gpgconf", "--homedir", str(keyring), "--kill", "gpg-agent"], check=False, capture=True)
    _dev_keyrings.clear()


def dev_signer(project: Project) -> Signer | None:
    """Return the signer of development builds, with the developer's key, when there is one."""
    keyring = dev_keyring(project)
    if not (keyring / "fingerprint").exists():
        return None
    _dev_keyrings.add(keyring)
    return Signer(key=(keyring / "fingerprint").read_text().strip(), gnupghome=keyring)


def key_signer(project: Project, key: str | None = None) -> Signer | None:
    """Return the signer of `key`, in the keyring of [sign], or else the one of [sign], or else the developer's."""
    signer = release_signer(project)
    if key:
        return Signer(fingerprint(key), signer.gnupghome if signer else None)
    return signer or dev_signer(project)


def build_signer(project: Project, key: str | None, *, final: bool) -> Signer:
    """Return the key signing the builds: `key`, or the default one, see key_signer(), or else, unless `final`, the
    developer's key, made now, as the development builds are never published by others.
    """
    if signer := key_signer(project, key):
        return signer
    if final:
        msg = "no key to sign the final builds: run xcraft key create, configure [sign], or use --key"
        raise SigningError(msg)
    return new_dev_key(project)


def new_dev_key(project: Project) -> Signer:
    """Make the developer's key, for the builds of dev mode and their publications, when there is none, and return
    it, telling it.
    """
    signer = create_dev_key(project, f"xcraft developer of {getpass.getuser()}@{socket.gethostname()}")
    console.print(
        f"[yellow]made the developer's key {signer.key}[/], in {dev_keyring(project)}, signing the builds: trusted by"
        " nobody, it only tells they were made on this machine; use --key or \\[sign] for another key"
    )
    return signer


def run_signer(project: Project) -> Signer:
    """Return the key signing the builds of the command: its own, see build_signer(), or else the one of dev mode."""
    if not project.signer:
        project.signer = build_signer(project, None, final=False)
    return project.signer


def use_signer(project: Project, key: str | None, *, final: bool, signer: Signer | None = None) -> None:
    """Make `signer`, or else the key signing the builds, see build_signer(), the one of the builds of the command,
    see run_signer(), checked to be in its keyring: before the builds, not after one.
    """
    project.signer = signer or build_signer(project, key, final=final)
    project.signer.public_key()


def snapshot_signer(
    project: Project, *, local: bool, dev_key: bool, key: str | None = None, dev_storage: bool = False
) -> Signer | None:
    """Return the key signing a snapshot: `key`, the developer's with `dev_key`, or the default one, see
    key_signer(), or none, for a `local` one only. One of the `dev_storage` without `key` is signed by the developer's
    key, made when there is none.
    """
    if key and dev_key:
        msg = "--key and --dev-key cannot be used together"
        raise SigningError(msg)
    if dev_storage and not (key or dev_key):
        return dev_signer(project) or new_dev_key(project)
    signer = dev_signer(project) if dev_key else key_signer(project, key)
    if dev_key and not signer:
        msg = "no developer's key: run xcraft key create"
        raise SigningError(msg)
    if not (signer or local):
        msg = "no key to sign the packages: run xcraft key create, configure [sign], or use --key"
        raise SigningError(msg)
    return signer


def iso_signer(project: Project, key: str | None) -> Signer:
    """Return the key signing the ISO of the checkout: `key`, or the default one, see key_signer(), or else the
    developer's, made now.
    """
    return key_signer(project, key) or new_dev_key(project)


def create_dev_key(project: Project, name: str) -> Signer:
    """Make the developer's key for development builds, `name` being its user id, and return its signer."""
    keyring = dev_keyring(project)
    if (keyring / "fingerprint").exists():
        msg = f"there is already a key in {keyring}"
        raise SigningError(msg)
    keyring.mkdir(parents=True, exist_ok=True, mode=0o700)
    _dev_keyrings.add(keyring)
    signer = Signer(key="", gnupghome=keyring)
    # without passphrase: only for test hosts
    signer.gpg("--passphrase", "", "--quick-generate-key", name, "ed25519", "sign", "never")
    fingerprints = [
        line.split(":")[9] for line in signer.gpg("--with-colons", "--list-secret-keys").splitlines()
        if line.startswith("fpr:")
    ]  # fmt: skip
    signer.key = fingerprints[0]
    (keyring / "fingerprint").write_text(f"{signer.key}\n")
    return signer


def repo_keys(project: Project) -> list[str]:
    """Return the URLs of the keys of the repositories of xcraft.toml."""
    return sorted({key for repo in project.config.repos.values() for key in (repo.gpgkey or "").split()})


def _fingerprints(key: Path, work: Path) -> set[str]:
    """Return the fingerprints of the primary keys of the file `key`, read by gpg in a keyring of `work`."""
    (home := work / "gnupg").mkdir(mode=0o700, exist_ok=True)
    try:
        listing = process.run(
            ["gpg", "--batch", "--homedir", str(home), "--show-keys", "--with-colons", str(key)], capture=True
        ).stdout
    except subprocess.CalledProcessError as e:
        msg = f"cannot read the key {key.name}: {e.stderr.strip()}"
        raise SigningError(msg) from e
    fingerprints, record = set(), ""
    for line in listing.splitlines():
        fields = line.split(":")
        if fields[0] == "fpr" and record == "pub":
            fingerprints.add(fields[9])
        if fields[0] in ("pub", "sub"):
            record = fields[0]
    return fingerprints


def key_paths(project: Project, work: Path) -> list[str]:
    """Return the paths of the keys of the repositories of xcraft.toml in the containers: those of files of the image
    as they are, the others in `work`, mounted on /work, as the checks have no network: from the cache, or else
    downloaded, then cached, once checked against the fingerprints of their repositories, as they are then.
    """
    pinned: dict[str, set[str]] = {}
    for repo in project.config.repos.values():
        for url in (repo.gpgkey or "").split():
            pinned.setdefault(url, set()).update(repo.fingerprints)
    paths = []
    for i, url in enumerate(repo_keys(project)):
        if url.startswith("file://"):
            paths.append(url.removeprefix("file://"))
            continue
        key = work / f"key-{i}.asc"
        cached = project.state / "cache/keys" / hashlib.sha256(url.encode()).hexdigest()
        if cached.exists() and (found := _fingerprints(cached, work)) and not found - pinned[url]:
            shutil.copyfile(cached, key)
        else:
            process.download(url, key)
            if not (found := _fingerprints(key, work)) or found - pinned[url]:
                keys = ", ".join(sorted(found)) or "none"
                msg = f"{url} gives the keys {keys}, not those of fingerprints in xcraft.toml"
                raise SigningError(msg)
            cached.parent.mkdir(parents=True, exist_ok=True)
            write_atomically(cached, key.read_text())
        paths.append(f"/work/{key.name}")
    return paths
