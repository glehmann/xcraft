"""xcraft login and logout."""

from __future__ import annotations

from typing import Annotated

import typer

from xcraft.commands import StorageName, remote_storage
from xcraft.display import console
from xcraft.project import Project
from xcraft.storage import remote

Storage = Annotated[StorageName, typer.Argument(help="Remote name from xcraft.toml.")]


def login(storage: Storage = "dev") -> None:
    """Check S3 credentials and save them in the desktop keyring.

    xcraft shows which configured buckets sharing these credentials are readable. Remotes with the same credentials
    setting in xcraft.toml share a keyring entry. AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY take precedence.
    """
    project = Project.find()
    selected = remote_storage(project, storage, write=False)
    given = remote.Credentials(typer.prompt("Access key ID").strip(), typer.prompt("Secret key", hide_input=True))
    remote.login(selected, given)
    console.print(f"[bold green]✓[/] Saved credentials '{selected.credentials_name}' in the keyring.")
    for name, other in sorted(project.config.remote.items()):
        if other.credentials_name == selected.credentials_name and other.s3_endpoint:
            readable = other is selected or remote.readable(other, given)
            console.print(f"  {name}, {other.bucket}: {'readable' if readable else '[yellow]not readable[/]'}")


def logout(storage: Storage = "dev") -> None:
    """Remove saved S3 credentials from the desktop keyring.

    This removes the entry for every remote that shares the same credentials name. Environment variables remain in
    effect.
    """
    name = remote_storage(Project.find(), storage, write=False).credentials_name
    console.print(
        f"Removed credentials '{name}' from the keyring."
        if remote.logout(name)
        else f"No credentials named '{name}' in the keyring."
    )
