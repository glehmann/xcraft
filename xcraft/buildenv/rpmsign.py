"""Signing and checking RPMs with rpm in the containers of the build environment.

The key stays with the host's gpg, see xcraft.signing: rpmsign reaches it through the restricted socket of its agent.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from typing import TYPE_CHECKING

from rich.markup import escape

from xcraft import process
from xcraft.buildenv import container
from xcraft.buildenv.container import ContainerError, side_image
from xcraft.display import console
from xcraft.process import sha256_of
from xcraft.signing import SigningError, key_paths

if TYPE_CHECKING:
    from pathlib import Path

    from xcraft.project import Project
    from xcraft.signing import Signer


def sign_rpms(signer: Signer, project: Project, *roots: Path) -> None:
    """Sign the RPMs under the `roots`, in place, with rpmsign in a container, and the key of `signer` through the
    host's gpg, replacing their signatures, if any.

    The container uses the restricted socket of the host's gpg agent, made for that: the secret key, in a keyring or
    an HSM, stays out of it.
    """
    rpms = {i: sorted(f.relative_to(root).as_posix() for f in root.rglob("*.rpm")) for i, root in enumerate(roots)}
    if not (rpms := {i: files for i, files in rpms.items() if files}):
        return
    env = signer.env()
    try:
        process.run(["gpg-connect-agent", "/bye"], capture=True, env=env)  # starts it
        socket = process.run(["gpgconf", "--list-dirs", "agent-extra-socket"], capture=True, env=env).stdout.strip()
    except subprocess.CalledProcessError as e:
        msg = f"no gpg agent: {e.stderr.strip()}"
        raise SigningError(msg) from e
    script = (
        "export GNUPGHOME=/tmp/gnupg && mkdir -m 700 $GNUPGHOME && echo no-autostart > $GNUPGHOME/gpg.conf"
        " && ln -s /gpg-agent $GNUPGHOME/S.gpg-agent && gpg --batch -q --import /work/key.asc"
        f" && xargs -a /work/rpms rpmsign --resign --define '_gpg_name {signer.key}'"
    )
    with project.tmp_dir("sign") as work:
        (work / "key.asc").write_text(signer.public_key())
        (work / "rpms").write_text("".join(f"/signed/{i}/{rpm}\n" for i, files in rpms.items() for rpm in files))
        try:
            container.run(
                project.on_host(),  # natively: the signatures do not depend on the architecture
                "sign",
                script,
                volumes=[*(f"{roots[i]}:/signed/{i}" for i in rpms), f"{work}:/work:ro", f"{socket}:/gpg-agent"],
                show=f"signing {sum(map(len, rpms.values()))} packages",
                image=side_image(project.on_host(), "sign"),
            )
        except ContainerError as e:
            msg = f"cannot sign the packages, see {project.state / 'logs/_sign.log'}"
            raise SigningError(msg) from e


def check_signatures(
    project: Project,
    root: Path,
    files: list[str],
    *,
    what: str,
    public_key: str | None = None,
    digests: dict[str, str] | None = None,
) -> None:
    """Check the packages `files`, relative to `root`, are signed with `public_key`, or the keys of the repositories
    of xcraft.toml, in the base image, rather than the build image, which installs the pinned packages without them,
    and is made of them. The SHA-256 of the files known already, `digests`, are not computed again.
    """
    if not files:
        return
    # all: a package without signature fails too
    check = "xargs -a /work/packages rpmkeys --checksig --define '_pkgverify_level all'"
    native = project.on_host()  # the checks do not depend on the architecture
    with project.tmp_dir("signatures") as work:
        if public_key:
            (work / "key.asc").write_text(public_key)
            imported = ["/work/key.asc"]
        else:
            imported = key_paths(project, work)
        # the keys themselves, which their URLs may give other ones of: those of the image are of its tag
        keys = [sha256_of(work / k.removeprefix("/work/")) if k.startswith("/work/") else k for k in imported]
        image = container.base_image(native)
        context = hashlib.sha256(json.dumps([image, check, keys]).encode()).hexdigest()
        cache = project.state / "cache/checks/signatures" / context
        known, digests = bool(digests), digests or {f: sha256_of(root / f) for f in files}
        if not (files := [f for f in files if not (cache / digests[f]).exists()]):
            return
        (work / "packages").write_text("".join(f"/checked/{f}\n" for f in files))
        db = "--define '_dbpath /tmp/keys'"
        importing = f"rpmkeys {db} --import {' '.join(imported)} && " if imported else ""
        check = f"mkdir /tmp/keys && {importing}{check} {db}"
        try:
            container.run(
                native,
                "signatures",
                f"{check} > /work/checks 2>&1",
                volumes=[f"{root}:/checked:ro", f"{work}:/work"],
                show=f"checking the signatures of the {what}",
                image=image,
            )
        except ContainerError:
            if not (work / "checks").exists():  # the container did not run
                raise
            for line in (work / "checks").read_text().splitlines():
                if not line.endswith(": digests signatures OK"):
                    console.print(f"[red]✗[/] {escape(line.removeprefix('/checked/'))}")
            msg = f"some {what} are not signed with {'their key' if public_key else 'the keys of the repositories'}"
            raise SigningError(msg) from None
    cache.mkdir(parents=True, exist_ok=True)
    for file in files:
        if known or sha256_of(root / file) == digests[file]:
            (cache / digests[file]).touch()
