"""The hosts reached over SSH: the test hosts of xcraft repo --host, and the builders, see xcraft.machines.builders."""

from __future__ import annotations

import shlex
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from xcraft import process

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path


@dataclass
class Host:
    """A host: its `name`, as given, and how ssh reaches it, with the `options` of ssh, like its port."""

    name: str
    destination: str
    options: list[str] = field(default_factory=list)

    def ssh(self, command: str) -> list[str]:
        """Return the command running `command` on the host, through ssh."""
        return ["ssh", *self.options, self.destination, command]

    def rsync(self, *args: str) -> None:
        """Copy files to or from the host with rsync, through the same ssh."""
        process.run(["rsync", "-a", "-e", shlex.join(["ssh", *self.options]), *args], capture=True)


def ssh_host(name: str) -> Host:
    """Return the host `name` as ssh takes it, or as ssh://[user@]host[:port], whose port rsync cannot take. Raise
    ValueError when it is not a host, like an option of ssh.
    """
    if name.startswith("-"):  # which ssh and rsync would take for options
        msg = f"Invalid SSH host: {name}. A host name cannot start with a hyphen."
        raise ValueError(msg)
    if not name.startswith("ssh://"):
        return Host(name, name)
    url = urlsplit(name)
    try:
        port = url.port
    except ValueError:
        port = -1
    user = f"{url.username}@" if url.username else ""
    # nor an option once parsed, like ssh://-oProxyCommand=...
    if not url.hostname or url.path or port == -1 or f"{user}{url.hostname}".startswith("-"):
        msg = f"Invalid SSH host: {name}. Use an SSH alias or ssh://[user@]host[:port]"
        raise ValueError(msg)
    return Host(name, f"{user}{url.hostname}", ["-p", str(port)] if port else [])


REMOTE = "/var/local/xcraft"
"""Where the repositories of development builds go on the test hosts, one per ID."""


def kept_packages(installed: list[str], rpms: list[str]) -> list[tuple[str, str]]:
    """Return the `installed` packages, as rpm -q gives them, of the names of the builds `rpms` but not those builds:
    after an upgrade, those installed are newer, or held.
    """
    built = {rpm.removesuffix(".rpm").rsplit("-", 2)[0]: rpm.removesuffix(".rpm") for rpm in rpms}
    return sorted(
        (nevra, built[name])
        for nevra in installed
        if " " not in nevra  # not the packages not installed
        and (name := nevra.rsplit("-", 2)[0]) in built
        and built[name] not in installed  # rather than next to it, like the kernels
    )


@contextmanager
def connected(host: Host) -> Generator[Host]:
    """Connect to `host` once, asking for its password, if any, before the activity of the copy, and yield it with the
    options of ssh sharing that connection.
    """
    # a short path: the socket of the connection is longer still, and Unix sockets are limited to about 100 bytes
    with tempfile.TemporaryDirectory(prefix="xcraft-ssh-") as tmp:
        shared = replace(host, options=[*host.options, "-o", f"ControlPath={tmp}/%C"])
        master = ["-o", "ControlMaster=yes", "-o", "ControlPersist=yes", "-f", "-N", host.destination]
        process.run(["ssh", *shared.options, *master])
        try:
            yield shared
        finally:
            process.run(["ssh", *shared.options, "-O", "exit", host.destination], check=False, capture=True)


def copy_repo(host: Host, output: Path, ident: str) -> str:
    """Copy the repository of development builds `ident` to `host` with its .repo file, and return where it is there.
    Its key is imported: dnf then uses it without asking, even with --assumeno.
    """
    remote, repo = f"{REMOTE}/{ident}", f"/etc/yum.repos.d/xcraft-{ident}.repo"
    process.run(host.ssh(f"mkdir -p {remote}"), capture=True)
    host.rsync("--delete", f"{output}/", f"{host.destination}:{remote}/")
    setup = (
        f"install -m 644 {remote}/xcraft-{ident}.repo /etc/yum.repos.d/"
        f" && rpm --import $(sed -n 's|^gpgkey=file://||p' {repo})"
        f" && dnf -y -q makecache --repo=xcraft-{ident}"
    )
    process.run(host.ssh(setup), capture=True)
    return remote


def install_packages(
    host: Host, output: Path, ident: str, binaries: list[str], *, upgraded: list[str]
) -> list[tuple[str, str]]:
    """Upgrade those of `upgraded` installed on `host`, and install `binaries`, from the repository `ident`. Its .repo
    file is removed then. Return those the host keeps in other builds, see kept_packages().
    """
    remote = f"{REMOTE}/{ident}"
    # the .repo file removed, whatever happened, for the host to keep its usual repositories only
    script = f"trap 'rm -f /etc/yum.repos.d/xcraft-{ident}.repo' EXIT\n"
    if upgraded:
        # those installed, upgraded, dnf upgrade failing on the others, and those obsoleting installed packages,
        # installed, replacing them, like openvswitch3.7 replacing openvswitch, which dnf upgrade does not
        ours = " ".join(f"-e {shlex.quote(b)}" for b in upgraded)
        script += (
            f"names=$(rpm -q --qf '%{{NAME}}\\n' {shlex.join(upgraded)} | grep -v ' ' || true)\n"
            f"new=$(for p in {remote}/*.rpm; do\n"
            "  rpm -qp --qf '[%{OBSOLETENAME}\\n]' \"$p\" 2>/dev/null |\n"
            "    xargs -r rpm -q --qf '%{NAME}\\n' | grep -qv ' ' && rpm -qp --qf '%{NAME}\\n' \"$p\" 2>/dev/null\n"
            f"done | grep -xF {ours} || true)\n"
            'if [ -z "$names$new" ]; then\n'
            '  echo "none of these packages is installed or replaces an installed one: nothing upgraded"\n'
            "fi\n"
            'if [ -n "$names" ]; then dnf -y upgrade --refresh $names || exit; fi\n'
            'if [ -n "$new" ]; then dnf -y install --refresh $new || exit; fi\n'
        )
    if binaries:
        script += f"dnf -y install --refresh {shlex.join(binaries)}\n"
    process.run(host.ssh(script))
    names = shlex.join(sorted({*upgraded, *binaries}))
    query = f"rpm -q --qf '%{{NAME}}-%{{VERSION}}-%{{RELEASE}}.%{{ARCH}}\\n' {names} || true"
    installed = process.run(host.ssh(query), capture=True).stdout.splitlines()
    return kept_packages(installed, sorted(p.name for p in output.glob("*.rpm")))
