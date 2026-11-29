"""xcraft login and logout."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft.commands import StorageName, remote_storage
from xcraft.display import console
from xcraft.project import Project
from xcraft.storage import remote

Storage = Annotated[StorageName, typer.Argument(help="Remote storage of the S3 server.")]


def login(storage: Storage = "dev") -> None:
    """Store the S3 credentials of a remote storage in the desktop keyring, once checked, and show which buckets they
    can read.

    They are stored under their name, credentials in xcraft.toml, for all the remotes sharing it. Those of the
    environment, AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, take precedence.
    """
    project = Project.find()
    selected = remote_storage(project, storage, write=False)
    given = remote.Credentials(typer.prompt("Access key ID").strip(), typer.prompt("Secret key", hide_input=True))
    remote.login(selected, given)
    console.print(f"[bold green]✓[/] credentials '{selected.credentials_name}' in the keyring")
    for name, other in sorted(project.config.remote.items()):
        if other.credentials_name == selected.credentials_name and other.s3_endpoint:
            readable = other is selected or remote.readable(other, given)
            console.print(f"  {name}, {other.bucket}: {'readable' if readable else '[yellow]not readable[/]'}")


def logout(storage: Storage = "dev") -> None:
    """Remove the S3 credentials of a remote storage from the desktop keyring, those of all the remotes sharing their
    name.
    """
    name = remote_storage(Project.find(), storage, write=False).credentials_name
    console.print(f"credentials '{name}' removed" if remote.logout(name) else f"no credentials '{name}' to remove")
