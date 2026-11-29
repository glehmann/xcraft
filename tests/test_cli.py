"""The command line: its commands and their help."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import typer

from tests import xcraft
from xcraft.__main__ import app

if TYPE_CHECKING:
    import pytest
    from typer._click.core import Command


def _commands(command: Command, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Command]]:
    """Return the subcommands of `command`, but the hidden ones, by path, with `command` itself."""
    subcommands = getattr(command, "commands", {}).items()
    return [(path, command)] + [p for name, c in subcommands if not c.hidden for p in _commands(c, (*path, name))]


def should_show_the_whole_help_of_every_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("typer.rich_utils.MAX_WIDTH", 200)  # not to cut the long words, like the paths
    for path, command in _commands(typer.main.get_command(app)):
        code, output = xcraft(*path, "--help")
        assert code == 0, f"{' '.join(path)}: {output}"
        # rich drops what it takes for markup, like a table of xcraft.toml, [iso], unless escaped
        texts = [command.help or "", *(getattr(p, "help", None) or "" for p in command.params)]
        for bracketed in {m for text in texts for m in re.findall(r"\[[^\]\s]+\]", text.replace("\\[", "["))}:
            assert bracketed in re.sub(r"\s+│?\s*", "", output), f"{' '.join(path)}: {bracketed} missing from {output}"
