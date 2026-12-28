"""The language server of the specs for the editors: specls, with the code actions of xcraft's commands on the specs."""

from __future__ import annotations

import contextlib
import difflib
import io
import itertools
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, TYPE_CHECKING
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, JsonValue, TypeAdapter
from rpm_version import evr_compare

from xcraft import process
from xcraft.buildenv import resolution
from xcraft.buildenv.lock import CONFLICT
from xcraft.builds.lint import packages_file, specls_command
from xcraft.packaging import release
from xcraft.packaging.specs import main_spec

if TYPE_CHECKING:
    from xcraft.project import Project

BUMP = "xcraft.bump"
RESOLVE = "xcraft.resolve"
_FAILED = -32803
"""The error of a request that failed, LSP's RequestFailed."""

type _Message = dict[str, JsonValue]
_MESSAGE: TypeAdapter[_Message] = TypeAdapter(_Message)
_TEXTS = TypeAdapter(dict[str, str])
"""The texts of the files, by path, that xcraft bump --buffers and xcraft resolve --buffers read and write."""


class _Document(BaseModel):
    uri: str
    version: int = 0
    text: str = ""


class _Change(BaseModel):
    range: dict[str, dict[str, int]] | None = None
    text: str


class _Context(BaseModel):
    only: list[str] | None = None


class _Params(BaseModel):
    """The parameters of the messages of the editor that the proxy reads."""

    textDocument: _Document | None = None  # noqa: N815, LSP's
    contentChanges: list[_Change] = []  # noqa: N815
    context: _Context = _Context()
    command: str = ""
    arguments: list[JsonValue] = []


def _read(stream: IO[bytes]) -> _Message | None:
    """Return the next message of `stream`, None at its end."""
    length = 0
    while (line := stream.readline()) not in (b"\r\n", b"\n"):
        if not line:
            return None
        name, _, value = line.decode().partition(":")
        length = int(value) if name.strip().lower() == "content-length" else length
    return _MESSAGE.validate_json(stream.read(length))


def _write(stream: IO[bytes], lock: threading.Lock, message: _Message) -> None:
    body = _MESSAGE.dump_json(message)
    with lock:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        stream.flush()


def _offset(text: str, position: dict[str, int]) -> int:
    """Return the offset in `text` of the LSP `position`, whose character counts UTF-16 code units."""
    start = 0
    for _ in range(position["line"]):
        if not (start := text.find("\n", start) + 1):
            return len(text)
    i, units = start, position["character"]
    while units > 0 and i < len(text) and text[i] != "\n":
        units -= len(text[i].encode("utf-16-le")) // 2
        i += 1
    return i


def _changed(text: str, changes: list[_Change]) -> str:
    """Return `text` with the `changes` of the editor, incremental or whole."""
    for change in changes:
        if change.range is None:
            text = change.text
        else:
            start, end = (_offset(text, change.range[k]) for k in ("start", "end"))
            text = f"{text[:start]}{change.text}{text[end:]}"
    return text


def _edits(old: str, new: str) -> list[JsonValue]:
    """Return the edits of `old` into `new`, one for each block of lines that differ, for the editor to keep the cursor
    where it is, but in those blocks. Their ranges are those of `old`, as LSP has them.
    """
    before, after = (io.StringIO(text).readlines() for text in (old, new))  # splitlines() splits on form feeds too
    edits: list[JsonValue] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        end: _Message = {"line": i2, "character": 0}
        if i2 == len(before) and old and not old.endswith("\n"):  # the last line, without a line end
            end = {"line": i2 - 1, "character": len(before[-1].encode("utf-16-le")) // 2}
        edits.append({"range": {"start": {"line": i1, "character": 0}, "end": end}, "newText": "".join(after[j1:j2])})
    return edits


def _changes(path: Path, new: str, uri: str | None, opened: dict[str, _Document]) -> list[JsonValue]:
    """Return the changes of the file `path` into `new`: of its text in the editor, open as `uri`, or else on disk, the
    file created when missing.
    """
    if uri:
        old = opened[uri]
        return [{"textDocument": {"uri": uri, "version": old.version}, "edits": _edits(old.text, new)}]
    created: list[JsonValue] = [] if path.exists() else [{"kind": "create", "uri": path.as_uri()}]
    old_text = path.read_text() if path.exists() else ""
    return [*created, {"textDocument": {"uri": path.as_uri(), "version": None}, "edits": _edits(old_text, new)}]


def _typed_version(spec: str) -> str | None:
    """Return the version of `spec`, None when it has none it can set, see release.set_version()."""
    try:
        return release.spec_version(spec)
    except ValueError:
        return None


def _path(uri: str) -> Path:
    return Path(unquote(urlparse(uri).path))


class _Proxy:
    """Pass the messages between the editor and specls, adding the code actions of xcraft's commands, which it runs."""

    def __init__(self, project: Project, editor: IO[bytes], server: IO[bytes]) -> None:
        self.project, self.editor, self.server = project, editor, server
        self.locks = threading.Lock(), threading.Lock()
        self.opened: dict[str, _Document] = {}
        self.latest = ""
        """The spec the editor opened, changed or asked actions for last, which the commands naming none change."""
        self.initialize: JsonValue = None
        self.actions: dict[JsonValue, list[JsonValue]] = {}
        """Ours, by request for code actions, added to the response of specls."""
        self.waiting: dict[str, queue.Queue[_Message]] = {}
        self.ids = itertools.count(1)

    def to_editor(self, message: _Message) -> None:
        _write(self.editor, self.locks[0], message)

    def to_server(self, message: _Message) -> None:
        _write(self.server, self.locks[1], message)

    def package(self, path: Path) -> str | None:
        """Return the package whose main spec is `path`, if any."""
        dirs = {d.resolve(): name for name, d in self.project.package_dirs.items()}
        name = dirs.get(path.parent.resolve())
        return name if name and main_spec(self.project.package_dirs[name]).name == path.name else None

    def code_actions(self, uri: str, only: list[str] | None) -> list[JsonValue]:
        """Return the code actions of xcraft's commands for the spec `uri`, of the kinds `only`, if given."""
        if not (opened := self.opened.get(uri)) or not (package := self.package(_path(uri))):
            return []
        text, actions = opened.text, []
        if CONFLICT.search(text):
            actions.append(("quickfix", f"Resolve release and changelog conflicts in {package}", RESOLVE, []))
        elif (typed := _typed_version(text)) and (old := release.entry_version(text)) and evr_compare(typed, old) > 0:
            actions.append(("refactor.rewrite", f"Update {package} to {typed}", BUMP, [typed]))
        else:
            actions.append(("refactor.rewrite", f"Bump the release of {package}", BUMP, []))
        return [
            {"title": title, "kind": kind, "command": {"title": title, "command": command, "arguments": [uri, *args]}}
            for kind, title, command, args in actions
            if not only or any(kind == o or kind.startswith(f"{o}.") for o in only)
        ]

    def request(self, method: str, params: _Message) -> _Message:
        """Send the request `method` to the editor, and return its result."""
        id_ = f"xcraft-{next(self.ids)}"
        answer: queue.Queue[_Message] = queue.Queue(maxsize=1)
        self.waiting[id_] = answer
        self.to_editor({"jsonrpc": "2.0", "id": id_, "method": method, "params": params})
        return answer.get()

    def command(self, name: str, arguments: list[JsonValue], opened: dict[str, _Document]) -> str:
        """Run xcraft bump or xcraft resolve on the spec in `arguments`, or the latest one, with the specs as the editor
        has them in `opened`, and return the messages of the command. The editor takes the files it changed as an edit,
        but when one of those it has open changed since: it fails then. The disk is left as it is.

        xcraft.bump updates the spec to the version in `arguments`, or else bumps its release. When the Version of the
        spec is that version already, as typed in the editor, it first goes back to the one of the latest changelog
        entry, for xcraft bump --version to update it.
        """
        uri = next((a for a in arguments if isinstance(a, str) and "://" in a), self.latest)
        version = next((a for a in arguments if isinstance(a, str) and "://" not in a), "")
        if uri not in opened or not (package := self.package(_path(uri))):
            msg = "Open a package spec before running this action."
            raise ValueError(msg)
        uris = {_path(u).resolve(): u for u in opened}  # the files of links
        texts = {str(path): opened[u].text for path, u in uris.items()}
        text = opened[uri].text
        if version and release.spec_version(text) == version and (old := release.entry_version(text)):
            texts[str(_path(uri).resolve())] = release.set_version(text, old)
        args = (
            ["resolve", package] if name == RESOLVE else ["bump", package, *(["--version", version] if version else [])]
        )
        env = os.environ | {"XCRAFT_PROJECT": str(self.project.root)}
        cmd = [sys.executable, "-m", "xcraft", *args, "--buffers"]
        done = process.run(cmd, check=False, capture=True, input=_TEXTS.dump_json(texts).decode(), env=env)
        output = done.stderr.strip()
        if done.returncode and not (name == RESOLVE and done.returncode == 1):  # 1: conflicts left
            raise RuntimeError(output or f"xcraft {args[0]} failed")
        changes = [
            change
            for path, new in _TEXTS.validate_json(done.stdout).items()
            for change in _changes(Path(path), new, uris.get(Path(path)), opened)
        ]
        edit: _Message = {"label": f"xcraft {args[0]}", "edit": {"documentChanges": changes}}
        if changes and not self.request("workspace/applyEdit", edit).get("applied"):
            msg = (
                f"{output}\nThe specs changed while xcraft was running. "
                "The editor skipped the update. Run the action again."
            )
            raise RuntimeError(msg)
        return output

    def execute(self, id_: JsonValue, name: str, arguments: list[JsonValue], opened: dict[str, _Document]) -> None:
        """Answer the request `id_` to run the command `name`, showing its output, see command()."""
        try:
            output = self.command(name, arguments, opened)
        except (RuntimeError, ValueError, OSError) as e:
            self.to_editor({"jsonrpc": "2.0", "method": "window/showMessage", "params": {"type": 1, "message": str(e)}})
            self.to_editor({"jsonrpc": "2.0", "id": id_, "error": {"code": _FAILED, "message": str(e)}})
            return
        if output:
            self.to_editor({"jsonrpc": "2.0", "method": "window/showMessage", "params": {"type": 3, "message": output}})
        self.to_editor({"jsonrpc": "2.0", "id": id_, "result": None})

    def track(self, method: JsonValue, document: _Document, changes: list[_Change]) -> None:
        """Track the text of the specs the editor has open, and the latest one, from its message `method`."""
        if method in ("textDocument/didOpen", "textDocument/didChange", "textDocument/codeAction"):
            self.latest = document.uri
        if method == "textDocument/didOpen":
            self.opened[document.uri] = document
        elif method == "textDocument/didChange" and (opened := self.opened.get(document.uri)):
            self.opened[document.uri] = document.model_copy(update={"text": _changed(opened.text, changes)})
        elif method == "textDocument/didClose":
            self.opened.pop(document.uri, None)

    def from_editor(self, message: _Message) -> None:
        """Track the specs the editor has open, run xcraft's commands, and pass the rest to specls."""
        method, id_ = message.get("method"), message.get("id")
        if method is None:
            if isinstance(id_, str) and id_ in self.waiting:
                answer = message.get("result")
                self.waiting.pop(id_).put(answer if isinstance(answer, dict) else {})
            else:
                self.to_server(message)
            return
        params = _Params.model_validate(message.get("params") or {})
        if document := params.textDocument:
            self.track(method, document, params.contentChanges)
        if document and method == "textDocument/codeAction":
            with contextlib.suppress(RuntimeError, ValueError, OSError):  # like git failing: only those of specls then
                self.actions[id_] = self.code_actions(document.uri, params.context.only)
        elif method == "workspace/executeCommand" and params.command in (BUMP, RESOLVE):
            args = (id_, params.command, params.arguments, dict(self.opened))
            threading.Thread(target=self.execute, args=args, daemon=True).start()
            return
        elif method == "initialize":
            self.initialize = id_
        self.to_server(message)

    def from_server(self, message: _Message) -> None:
        """Add xcraft's commands to the capabilities of specls, and their actions to its code actions."""
        id_, result = message.get("id"), message.get("result")
        if "method" not in message and id_ == self.initialize and isinstance(result, dict):
            capabilities = result.get("capabilities")
            provider = capabilities.setdefault("executeCommandProvider", {}) if isinstance(capabilities, dict) else None
            if isinstance(provider, dict) and isinstance(commands := provider.setdefault("commands", []), list):
                commands += [BUMP, RESOLVE]
        elif "method" not in message and id_ in self.actions:
            message["result"] = [*(result if isinstance(result, list) else []), *self.actions.pop(id_)]
        self.to_editor(message)

    def relay(self, server: IO[bytes]) -> None:
        """Pass the messages of specls on `server` to the editor, see from_server()."""
        while (message := _read(server)) is not None:
            self.from_server(message)


def _unavailable(error: str, requests: IO[bytes], answers: IO[bytes]) -> None:
    """Answer the messages on `requests` in place of specls, which `error` kept from starting, on `answers`: with the
    error as a message and as the diagnostic of the specs opened, for the code actions of xcraft's commands to work.
    """
    lock, text = threading.Lock(), f"specls is not running: {error}"
    while (message := _read(requests)) is not None:
        method, id_ = message.get("method"), message.get("id")
        document = _Params.model_validate(message.get("params") or {}).textDocument
        answer: _Message | None = None
        if method == "initialized":
            answer = {"method": "window/showMessage", "params": {"type": 1, "message": text}}
        elif method in ("textDocument/didOpen", "textDocument/didChange") and document:
            start: _Message = {"line": 0, "character": 0}
            diagnostic: _Message = {"range": {"start": start, "end": start}, "severity": 1, "message": text}
            answer = {
                "method": "textDocument/publishDiagnostics",
                "params": {"uri": document.uri, "diagnostics": [diagnostic]},
            }
        elif id_ is not None:
            capabilities: _Message = {"textDocumentSync": 2, "codeActionProvider": True}
            answer = {"id": id_, "result": {"capabilities": capabilities} if method == "initialize" else None}
        if answer:
            _write(answers, lock, {"jsonrpc": "2.0", **answer})
        if method == "exit":
            break
    answers.close()


def _write_packages(project: Project) -> None:
    """Write the upstream packages specls completes the dependencies with, or show why not in the log of the editor."""
    try:
        resolution.write_packages(project.on_host(), packages_file(project))
    except (RuntimeError, ValueError, OSError) as e:
        print(f"error: Listing upstream packages failed: {e}", file=sys.stderr)  # noqa: T201, for the log of the editor


def serve(project: Project) -> int:
    """Run the language server of the specs on stdin and stdout, and return its exit status.

    It is specls, see specls_command(), with xcraft bump and xcraft resolve as commands, and their code actions on the
    spec as the editor has it:

    - "Resolve the conflicts" when it has conflict markers, see xcraft resolve;
    - "Update <package> to <version>" when its Version is not the one of its latest changelog entry, but newer;
    - "Bump the release" otherwise, with the warning of xcraft bump when the branch bumped it already.

    When specls can't start, like when the lint image can't be made, the error is shown, and is the diagnostic of the
    specs, but the code actions are still offered.

    The upstream packages, which specls completes the dependencies with, are listed meanwhile, when the lock changed,
    for specls to read them once listed.
    """
    # the protocol's, while what xcraft and the commands it runs print goes to stderr
    editor = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    try:
        server: subprocess.Popen[bytes] | None = subprocess.Popen(
            specls_command(project), stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
    except (RuntimeError, ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)  # noqa: T201, for the log of the editor
        server, (requests, to_server), (from_server, answers) = None, os.pipe(), os.pipe()
        stdin, stdout = os.fdopen(to_server, "wb"), os.fdopen(from_server, "rb")
        args = (str(e), os.fdopen(requests, "rb"), os.fdopen(answers, "wb"))
        threading.Thread(target=_unavailable, args=args, daemon=True).start()
    else:
        assert server.stdin  # noqa: S101, piped
        assert server.stdout  # noqa: S101
        stdin, stdout = server.stdin, server.stdout
        threading.Thread(target=_write_packages, args=(project,), daemon=True).start()
    proxy = _Proxy(project, editor, stdin)
    relay = threading.Thread(target=proxy.relay, args=(stdout,))
    relay.start()
    while (message := _read(sys.stdin.buffer)) is not None:
        proxy.from_editor(message)
        if message.get("method") == "exit":
            break
    stdin.close()
    relay.join()
    return server.wait() if server else 0
