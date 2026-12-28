"""xcraft key."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape

from xcraft.display import console
from xcraft.process import git
from xcraft.project import Project
from xcraft.signing import create_dev_key, dev_keyring, dev_signer

app = typer.Typer(
    name="key",
    help="Manage the developer signing key for this checkout. The key signs development builds.",
    no_args_is_help=True,
)


@app.command()
def create(
    name: Annotated[
        str | None,
        typer.Option(help="Set the key's user ID. Defaults to your Git identity marked for development builds."),
    ] = None,
) -> None:
    """Create a developer signing key for this checkout.

    xcraft stores the key without a passphrase in a separate keyring. The key signs development builds.
    """
    project = Project.find()
    if not name:
        user, email = (git("-C", str(project.root), "config", key) for key in ("user.name", "user.email"))
        name = f"{user} (xcraft development builds) <{email}>"
    signer = create_dev_key(project, name)
    console.print(f"[bold green]✓[/] key {signer.key} in {dev_keyring(project)}, for: {escape(name)}")
    console.print(
        "Without --key or \\[sign], it signs the development builds. Test hosts receive the public key with "
        "the development repositories."
    )


@app.command()
def show(
    export: Annotated[bool, typer.Option("--export", help="Print the public key.")] = False,
) -> None:
    """Show the developer signing key."""
    project = Project.find()
    if not (signer := dev_signer(project)):
        console.print("No developer key found. Run xcraft key create")
        raise typer.Exit(1)
    if export:
        console.print(signer.public_key(), end="", markup=False)
        return
    console.print(signer.key)
    console.print(signer.gpg("--list-keys", signer.key), end="", markup=False)
