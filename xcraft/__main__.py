"""xcraft command line."""

from __future__ import annotations

import contextlib
import importlib.metadata
import inspect
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import tomllib
from typing import TYPE_CHECKING, Annotated, ClassVar

import typer
from rich.text import Text
from typer import _completion_shared
from typer.core import TyperCommand, TyperGroup, TyperOption

from xcraft import process, signing, timings
from xcraft.buildenv import buildlock, pinned, resolution
from xcraft.buildenv.lock import LockedError
from xcraft.builds import buildid
from xcraft.commands import (
    boot,
    branch,
    build,
    bump,
    clean,
    contents,
    doctor,
    fetch,
    graph,
    history,
    import_,
    info,
    iso,
    key,
    link,
    lint,
    lock,
    log,
    login,
    lsp,
    mirror,
    patchset,
    prune,
    publish,
    push,
    repo,
    reproduce,
    resolve,
    reuse,
    shell,
    status,
    unpublish,
    verify,
    vm,
)
from xcraft.commands import timings as spent  # not to hide xcraft.timings
from xcraft.display import console, known_commands, messages, warn
from xcraft.project import Project
from xcraft.storage import trees

if TYPE_CHECKING:
    from pathlib import Path

    from rich.console import RenderableType
    from typer._click import Context, HelpFormatter

# Typer's Rich help does not use Click's max_content_width: its width, from $TERMINAL_WIDTH, which typer.rich_utils
# reads once imported, for the help and the errors only, rather than at each start, like for each completion.
os.environ["TERMINAL_WIDTH"] = str(min(120, console.width, int(os.environ.get("TERMINAL_WIDTH") or 120)))

_FISH_COMPLETION = """
function __%(complete_func)s
    set -g __%(complete_func)s_items (env %(autocomplete_var)s=complete_fish _TYPER_COMPLETE_FISH_ACTION=get-args \\
        _TYPER_COMPLETE_ARGS=(commandline -cp) %(prog_name)s)
    test -n "$__%(complete_func)s_items"
end
complete --command %(prog_name)s --no-files --condition __%(complete_func)s \\
    --arguments '(printf "%%s\\n" $__%(complete_func)s_items)'
"""
"""The completion of fish: typer's runs xcraft twice, to know whether there are completions, then to get them; this one
once only."""
_completion_shared._completion_scripts["fish"] = _FISH_COMPLETION  # noqa: SLF001, which typer has no API to change

_option_type = TyperOption.display_type_rich


def _flag_type(self: TyperOption, ctx: Context) -> str | None:
    """Return the type of the option `self` in the help, but none for a flag: typer shows <bool>, which takes the room
    of the names of the options.
    """
    return None if self.is_flag else _option_type(self, ctx)


TyperOption.display_type_rich = _flag_type  # which typer has no API to change

_ORDER: dict[str, int] = {}
"""The position of each command in its panel, by name."""


def _restyle_help() -> None:
    """Make the help of the options fold the words longer than its column, like paths, which typer cuts, and show the
    text of the help undimmed: once needed only, as typer.rich_utils is not imported otherwise.
    """
    from rich.columns import Columns  # noqa: PLC0415, for --help only
    from typer import rich_utils  # noqa: PLC0415

    def folded(texts: list[RenderableType]) -> Columns:
        for text in texts:
            if isinstance(text, Text):
                text.overflow = "fold"
        return Columns(texts)

    rich_utils.__dict__["Columns"] = folded  # of the help of an option, which typer has no API to change
    # Typer dims the paragraphs after the first. Some terminals stop dimming after an option, until the end of the
    # line, so the help is not dimmed at all.
    rich_utils.__dict__["STYLE_HELPTEXT"] = ""


class _Command(TyperCommand):
    """A command whose help has its long words whole."""

    def format_help(self, ctx: Context, formatter: HelpFormatter) -> None:
        _restyle_help()
        super().format_help(ctx, formatter)


class _Subcommands(TyperGroup):
    """A group of commands whose help has its long words whole."""

    def format_help(self, ctx: Context, formatter: HelpFormatter) -> None:
        _restyle_help()
        super().format_help(ctx, formatter)


class _Group(_Subcommands):
    """The commands in the order of their panels, rather than typer's, which lists the groups after the commands."""

    def list_commands(self, ctx: Context) -> list[str]:
        return sorted(super().list_commands(ctx), key=lambda name: _ORDER.get(name, len(_ORDER)))


app = typer.Typer(
    cls=_Group,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
# first in xcraft vm, as it makes the VM the others control
vm.app.command("boot-iso")(boot.boot_iso)
vm.app.registered_commands.insert(0, vm.app.registered_commands.pop())
# the panels along the pipeline, like the packages of the code, see docs/code-overview.md, but for iso, built like
# the packages; in each, the commands in the order of their use
for panel, commands in {
    "Packaging": [
        import_.import_,
        bump.bump,
        patchset.patchset,
        link.link,
        link.unlink,
        resolve.resolve,
        resolve.merge_spec,
        history.history,
    ],
    "Build environment": [lock.lock, graph.graph, reuse.reuse],
    "Builds": [
        status.status,
        build.build,
        log.log,
        info.info,
        shell.shell,
        lint.lint,
        reproduce.reproduce,
        repo.repo,
        iso.iso,
        lsp.lsp,
        clean.clean,
    ],
    "Distribution": [
        contents.contents_,
        publish.publish,
        branch.app,
        mirror.mirror,
        unpublish.unpublish,
        prune.prune,
    ],
    "Machines": [vm.app],
    "Storage": [login.login, login.logout, push.app, fetch.app, verify.verify],
    "Setup": [doctor.doctor, key.app],
}.items():
    for command in commands:
        if isinstance(command, typer.Typer):
            app.add_typer(command, cls=_Subcommands, rich_help_panel=panel)
            _ORDER[str(command.info.name)] = len(_ORDER)
        else:
            app.command(name := command.__name__.removesuffix("_").replace("_", "-"), rich_help_panel=panel)(command)
            _ORDER[name] = len(_ORDER)
app.command("st", hidden=True)(status.status)
app.command("boot", hidden=True)(boot.boot)
app.command("keys", hidden=True)(build.keys)
app.command("timings", hidden=True)(spent.timings)
# short names, like xcraft st
vm.app.command("st", hidden=True)(vm.status)
vm.app.command("boot", hidden=True)(boot.boot_iso)


def _pinned(root: Path) -> str | None:
    try:
        lock = tomllib.loads((root / "uv.lock").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    package = next((p for p in lock.get("package", []) if p.get("name") == "xcraft"), {})
    git = package.get("source", {}).get("git")
    return str(git).rpartition("#")[2] if git else (str(version) if (version := package.get("version")) else None)


def _warn_of_another_xcraft() -> None:
    """Warn when this process runs another xcraft than the one the uv.lock of the project pins, whose builds have other
    keys: not one installed from a directory, nor out of a project. The metadata is that of the installed xcraft, which
    has a RECORD, not that of a build left in a checkout first in sys.path.
    """
    # out of a project, or of an invalid one; StopIteration: no installed xcraft
    with contextlib.suppress(RuntimeError, ValueError, OSError, StopIteration):
        root = Project.find(use=False).root
        dist = next(d for d in importlib.metadata.distributions(name="xcraft") if d.read_text("RECORD") is not None)
        direct = json.loads(dist.read_text("direct_url.json") or "{}")
        running = direct.get("vcs_info", {}).get("commit_id", dist.version)
        if "dir_info" not in direct and (pinned := _pinned(root)) and running != pinned:
            warn(
                f"Running xcraft {running[:12]}. This project pins {pinned[:12]} in uv.lock. "
                "To run the project's version, use uv run xcraft"
            )


@app.callback()
def options(
    ctx: typer.Context,
    trace: Annotated[  # noqa: ARG001, handled by main(), declared for --help
        bool, typer.Option("--trace", help="Show a stack trace on failure.")
    ] = False,
    debug: Annotated[  # noqa: ARG001, handled by main(), declared for --help
        bool, typer.Option("--debug", help="Show the commands xcraft runs.")
    ] = False,
) -> None:
    """Build and publish XCP-ng packages, repositories and installation ISOs.

    Use xcraft COMMAND --help for details. Place --trace and --debug before or after the xcraft command, but before
    -- or the guest command in xcraft vm ssh.
    """
    # what another command, in the same process like the tests, read
    trees.forget()
    resolution.forget()
    pinned.forget()
    buildid.forget()
    ctx.call_on_close(signing.stop_agents)
    ctx.call_on_close(_check_locked)
    _warn_of_another_xcraft()


def _check_locked() -> None:
    """Show the dependencies that the builds found and the lock of the builds does not have, with --locked, and fail
    the command, unless it fails already: main() shows its error too, but for a change of the locks or the build IDs
    that --locked forbids, which xcraft build --ids, after the commands shown, makes.
    """
    if buildlock.report_deferred():
        failure = sys.exc_info()[1]
        if (
            failure is None
            or isinstance(failure, LockedError)
            or getattr(failure, "exit_code", getattr(failure, "code", 1)) == 0
        ):
            raise typer.Exit(1)


def _reflowed(doc: str | None) -> str | None:
    """Return the docstring `doc` with each paragraph on one line, for typer, which wraps them, but keeps their line
    breaks otherwise. Each item of a list, a line starting with "- ", stays on a line of its own.
    """
    return doc and "\n\n".join(re.sub(r"\n(?!- )\s*", " ", p) for p in inspect.cleandoc(doc).split("\n\n"))


def _configure(typer_app: typer.Typer) -> list[str]:
    """Set up help and collect command names from the registrations, without building the Click tree twice."""
    names = []
    if callback := typer_app.registered_callback:
        callback.help = callback.help or _reflowed(getattr(callback.callback, "__doc__", None))
    for command in typer_app.registered_commands:
        command.cls = _Command
        command.help = command.help or _reflowed(getattr(command.callback, "__doc__", None))
        names.append(command.name or typer.main.get_command_name(getattr(command.callback, "__name__", "")))
    for group in typer_app.registered_groups:
        if child := group.typer_instance:
            if name := group.name or child.info.name:
                names.append(name)
            names.extend(_configure(child))
    return names


known_commands(_configure(app))


class _Handler(logging.Handler):
    """Show the log messages on whole lines above the progress of the activities, after their level in its color, like
    debug: in blue.
    """

    _COLORS: ClassVar = {logging.DEBUG: "blue", logging.WARNING: "yellow", logging.ERROR: "red"}

    def emit(self, record: logging.LogRecord) -> None:
        level = Text(f"{record.levelname.lower()}:", self._COLORS.get(record.levelno, ""))
        messages.print(Text.assemble(level, " ", self.format(record)))


_interrupted: list[int] = []
"""The signal interrupting the command, if any: typer turns Ctrl-C into an exit, like the other ones."""


def _interrupt(signum: int, _frame: object) -> None:
    _interrupted.append(signum)
    raise KeyboardInterrupt


def _exit_interrupted() -> None:
    """Exit at once, without waiting for the threads still transferring, but stopping the gpg agents the command
    started.
    """
    signing.stop_agents()
    timings.save(sys.argv[1:], 130)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(130)


def _own_args(args: list[str]) -> int:
    """Return how many of `args` are xcraft's: those before --, or the command xcraft vm ssh runs in the guest."""
    end = args.index("--") if "--" in args else len(args)
    words = [
        i
        for i, arg in enumerate(args[:end])
        if not arg.startswith("-") and (i == 0 or args[i - 1] not in ("--arch", "--vm-dir"))
    ]
    return words[2] if [args[i] for i in words[:2]] == ["vm", "ssh"] and len(words) > 2 else end  # noqa: PLR2004, vm ssh, then the command


def main() -> None:
    """Run the command line, showing errors without a stack trace unless --trace, and exiting at once when stopped."""
    socket.setdefaulttimeout(60)  # the downloads, from servers not answering anymore: boto3 has its own
    signal.signal(signal.SIGINT, _interrupt)
    for signum in (signal.SIGTERM, signal.SIGHUP):  # like Ctrl-C, or the containers of the builds would go on
        if signal.getsignal(signum) != signal.SIG_IGN:  # as nohup does
            signal.signal(signum, _interrupt)
    args = sys.argv[1:]
    end = _own_args(args)
    process.log.addHandler(_Handler())  # the warnings, after warning: as display.warn() shows them
    process.log.setLevel(logging.DEBUG if "--debug" in args[:end] else logging.WARNING)
    code = 1
    try:
        app(args=[arg for arg in args[:end] if arg not in ("--debug", "--trace")] + args[end:])
    except KeyboardInterrupt:
        _exit_interrupted()
    except SystemExit as e:
        if _interrupted:
            _exit_interrupted()
        code = e.code if isinstance(e.code, int) else int(e.code is not None)
        raise
    except Exception as exc:
        if "--trace" in args[:end]:
            raise
        known = isinstance(exc, (RuntimeError, OSError, ValueError, subprocess.SubprocessError))
        # like KeyError('x'), whose message alone would be 'x'
        text = str(exc) if str(exc) and known else f"{type(exc).__name__}: {exc}".removesuffix(": ")
        messages.print(Text.assemble(("error:", "red"), f" {text}"))
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            messages.print(exc.stderr.strip(), markup=False)
        sys.exit(1)
    finally:
        timings.save(args, code)


if __name__ == "__main__":
    main()
