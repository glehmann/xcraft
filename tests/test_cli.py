"""The command line: its commands and their help."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

import typer
from rich.errors import StyleSyntaxError
from rich.style import Style

from tests import edit, xcraft
from xcraft.__main__ import app

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from typer._click.core import Command


def _commands(command: Command, path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Command]]:
    """Return the subcommands of `command`, but the hidden ones, by path, with `command` itself."""
    subcommands = getattr(command, "commands", {}).items()
    return [(path, command)] + [p for name, c in subcommands if not c.hidden for p in _commands(c, (*path, name))]


def _is_style(text: str) -> bool:
    try:
        Style.parse(text)
    except StyleSyntaxError:
        return False
    return True


def should_show_the_whole_help_of_every_command(monkeypatch: pytest.MonkeyPatch) -> None:
    for width in (60, 80):  # folding the long words, like the paths, rather than cutting them
        monkeypatch.setattr("typer.rich_utils.MAX_WIDTH", width)
        for path, _ in _commands(typer.main.get_command(app)):
            assert "…" not in xcraft(*path, "--help")[1], f"{' '.join(path)} at {width} columns"
    monkeypatch.setattr("typer.rich_utils.MAX_WIDTH", 200)
    for path, command in _commands(typer.main.get_command(app)):
        code, output = xcraft(*path, "--help")
        assert code == 0, f"{' '.join(path)}: {output}"
        # rich drops what it takes for markup, like a table of xcraft.toml, [iso], unless escaped: the styles and their
        # ends, like [dim] and [/], are markup on purpose
        texts = [command.help or "", *(getattr(p, "help", None) or "" for p in command.params)]
        for bracketed in {m for text in texts for m in re.findall(r"\[[^\]\s]+\]", text.replace("\\[", "["))}:
            if bracketed.startswith("[/") or _is_style(bracketed[1:-1]):
                continue
            assert bracketed in re.sub(r"\s+│?\s*", "", output), f"{' '.join(path)}: {bracketed} missing from {output}"


def should_show_stack_traces_when_asked_anywhere_but_in_the_command_of_the_guest(tmp_path: Path) -> None:
    for args, shown in {
        ("--trace", "vm", "status"): True,
        ("vm", "status", "--trace"): True,
        ("vm", "ssh", "--trace", "--arch", "x86_64", "ls"): True,
        ("vm", "ssh", "--arch", "x86_64", "ls", "--trace"): False,
        ("vm", "ssh", "--", "ls", "--trace"): False,
    }.items():
        cmd = [sys.executable, "-m", "xcraft", *args]
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=False, cwd=tmp_path, env={**os.environ, "XCRAFT_PROJECT": "."}
        )
        assert result.returncode == 1, f"{args}: {result.stderr}"
        assert "no xcraft.toml" in result.stderr, args
        assert ("Traceback" in result.stderr) == shown, args


def should_warn_when_running_another_xcraft_than_the_project_pins(
    unprepared_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = "a" * 40
    (unprepared_root / "uv.lock").write_text(
        f'[[package]]\nname = "xcraft"\nversion = "0.1.0"\nsource = {{ git = "x?rev={pinned}#{pinned}" }}\n'
    )
    # the metadata of a setuptools build left in a checkout, first in sys.path, but not installed: no RECORD
    stale = SimpleNamespace(version="0.1.0", read_text=lambda _: None)
    # not for one under development, installed from a directory
    for installed, warned in (
        ({"dir_info": {"editable": True}}, False),
        ({"dir_info": {}}, False),
        ({"vcs_info": {"commit_id": pinned}}, False),
        ({"vcs_info": {"commit_id": "b" * 40}}, True),
    ):
        texts = {"RECORD": "", "direct_url.json": json.dumps(installed)}
        dist = SimpleNamespace(version="0.1.0", read_text=texts.get)
        monkeypatch.setattr(importlib.metadata, "distributions", lambda dist=dist, **_: iter((stale, dist)))
        code, output = xcraft("log", "--help")
        assert code == 0, output
        assert ("xcraft bbbbbbbbbbbb runs, but the project pins aaaaaaaaaaaa" in " ".join(output.split())) == warned


def should_show_what_the_commands_spent_their_time_on(root: Path) -> None:
    assert xcraft("timings")[1].strip() == "no timings in the last 7 days"
    for comment in ("# one", "# two"):
        edit(root, comment)  # for status to parse the spec again
        subprocess.run([sys.executable, "-m", "xcraft", "status"], capture_output=True, check=True, cwd=root)
    code, output = xcraft("timings", "--command", "status")
    assert code == 0, output
    runs = {line.rsplit(maxsplit=5)[0]: line.split()[-5] for line in output.splitlines() if line.strip()}
    assert runs["status"] == "2", output
    assert runs["parsing the specs"] == "2", output  # its steps, as it shows them
    assert xcraft("timings", "--command", "build")[1].strip() == "no timings in the last 7 days of xcraft build"
