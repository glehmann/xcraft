"""rpmlint on the specs and the binary packages of the fixture packages, in the lint image."""

from __future__ import annotations

import io
import itertools
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from tests import commit_base, git, xcraft
from xcraft.builds.editors import _edits
from xcraft.builds.lint import _RUN, packages_file
from xcraft.project import Project


@pytest.fixture
def root(root: Path) -> Path:
    """Return the project, on a branch of its main one, for its builds to be development builds."""
    commit_base(root)
    git(root, "checkout", "-qb", "feature")
    return root


def replace(path: Path, old: str, new: str) -> None:
    """Replace the first `old` of the file `path`, which has it, by `new`."""
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def _spec_error(root: Path) -> Path:
    """Return the spec of trivial, given an error of rpmlint, use-of-RPM_SOURCE_DIR."""
    spec = root / "base/trivial/trivial.spec"
    replace(spec, "%build\ncd %{name}-%{version}", "%build\ncd %{name}-%{version} && ls $RPM_SOURCE_DIR")
    return spec


def should_report_the_errors_of_the_specs(root: Path) -> None:
    spec = _spec_error(root)
    code, output = xcraft("lint", "trivial")
    assert code == 1, output
    assert f"{spec}:16: E: use-of-RPM_SOURCE_DIR" in output
    assert "No builds available for these packages. Checked their specs only: trivial" in output
    # alone, for the editors: its findings only
    code, output = xcraft("lint", "--spec", str(spec))
    assert code == 1, output
    assert f"{spec}:16: E: use-of-RPM_SOURCE_DIR" in output
    assert all(line.startswith(str(spec)) for line in output.splitlines()), output
    # several, like those a push changes, for the hooks of git
    other = root / "base/with-deps/with-deps.spec"
    code, output = xcraft("lint", "--spec", str(spec), "--spec", str(other))
    assert code == 1, output
    assert f"{spec}:16: E: use-of-RPM_SOURCE_DIR" in output
    assert all(line.startswith((str(spec), str(other))) for line in output.splitlines()), output
    code, output = xcraft("lint", "--spec", str(other))
    assert code == 0, output
    # all those of a package directory, whatever their order
    (extra := spec.with_name("extra.spec")).write_text(other.read_text())
    code, output = xcraft("lint", "--spec", str(spec), "--spec", str(extra))
    assert code == 1, output
    assert f"{spec}:16: E: use-of-RPM_SOURCE_DIR" in output
    extra.unlink()
    code, output = xcraft("lint", "--spec", str(root / "xcraft.toml"))
    assert code == 2, output
    assert "not in the directory of a package" in " ".join(output.replace("│", "").split())


def should_report_the_errors_of_rpm_on_their_line_of_the_spec(root: Path) -> None:
    # which rpmlint reports without it, as specfile-error
    spec = root / "base/trivial/trivial.spec"
    replace(spec, "* Mon Jul 10", "* Web Jul 10")
    code, output = xcraft("lint", "--spec", str(spec))
    assert code == 1, output
    assert f"{spec}:27: E: specfile-error error: bad date in %changelog: Web Jul 10" in output
    replace(spec, "* Web Jul 10", "* Mon Jul 10")
    replace(spec, "License: MIT\n", "License: MIT\nFoo: bar\n")
    code, output = xcraft("lint", "--spec", str(spec))
    assert code == 1, output
    assert f"{spec}:6: E: specfile-error error: line 6: Unknown tag: Foo: bar" in output


def should_report_the_build_directories_named_after_the_version(root: Path) -> None:
    # which the compiler cache does not find again with the next version, at the %setup setting it
    spec = root / "base/trivial/trivial.spec"
    replace(spec, "rm -rf %{name}-%{version}\nmkdir %{name}-%{version}", "%setup -q -c -T")
    code, output = xcraft("lint", "--spec", str(spec))
    assert code == 1, output
    assert f"{spec}:12: E: versioned-build-directory trivial-1.0" in output
    replace(spec, "%setup -q -c -T", "%setup -q -c -T -n %{name}")
    code, output = xcraft("lint", "--spec", str(spec))
    assert code == 0, output
    assert "versioned-build-directory" not in output


def should_warn_about_literal_build_ids(root: Path) -> None:
    # those comparing the releases of other builds, in their dependencies, conditions, macros, scripts and what their
    # Provides compute; not in what a Provides declares, a comment, the changelog, whatever its case, or a version
    spec = root / "base/trivial/trivial.spec"
    replace(
        spec,
        "%description",
        "BuildRequires: (provider >= 1:2.0-1+b3.1~2.dev or fallback)\n"
        "Provides: provider = 2.0-1+b1\n"
        "Provides: %{lua: print(rpm.expand('%{?provider_release}') == '1+b2' and 'new-abi' or 'old-abi')}\n"
        "BuildRequires: beta >= 1.2+b12eta\n"
        "# BuildRequires: commented >= 2.0-1+b1\n"
        '%if v"%{provider_release}" >= v"1+b2"\n'
        "%endif\n"
        "%global newer %{lua: print(rpm.expand('%{?provider_release}') == '1+b2' and 1 or 0)}\n"
        "%description",
    )
    replace(spec, "%install\n", "%install\ncase '%{provider_release}' in 1+b1|*~*) ;; esac\n")
    replace(spec, "%changelog\n", "%Changelog\n")
    replace(spec, "- Initial package", "- Initial package, with provider 1.0-1+b1")
    code, output = xcraft("lint", "--spec", str(spec))
    assert code == 0, output
    lines = spec.read_text().splitlines()
    assert [line for line in output.splitlines() if "literal-build-id" in line] == [
        f"{spec}:{next(n for n, line in enumerate(lines, 1) if source in line)}: W: literal-build-id {found}"
        for source, found in (
            ("BuildRequires: (provider", "1:2.0-1+b3.1~2.dev"),
            ("Provides: %{lua:", "1+b2"),
            ("%if", "1+b2"),
            ("%global newer", "1+b2"),
            ("case", "1+b1"),
        )
    ]


def should_fail_final_builds_when_the_spec_has_errors(root: Path) -> None:
    _spec_error(root)
    # failing the development builds with --lint
    code, output = xcraft("build", "--lint", "trivial")
    assert code == 1, output
    assert "✗ trivial: rpmlint found errors in the spec" in output
    # or else shown before them, which go on, and named at the end
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert output.index("E: use-of-RPM_SOURCE_DIR") < output.index("✓ trivial built")
    assert "warning: rpmlint found errors in trivial. These errors fail final builds, like those of CI" in output
    assert (
        "hint: Run xcraft lint trivial to see the errors. Add --lint to the development build to fail on them."
        in output
    )
    # but fail the final builds
    code, output = xcraft("build", "--final", "trivial")
    assert code == 1, output
    assert "✗ trivial: rpmlint found errors in the spec" in output


def should_skip_the_lint_of_development_builds_with_no_lint(root: Path) -> None:
    _spec_error(root)
    code, output = xcraft("build", "--no-lint", "trivial")
    assert code == 0, output
    assert "use-of-RPM_SOURCE_DIR" not in output
    assert "rpmlint found errors" not in output
    # never the final builds
    code, output = xcraft("build", "--no-lint", "--final", "trivial")
    assert code == 2, output
    assert "Final builds always run rpmlint. Remove --no-lint." in " ".join(output.replace("│", "").split())


def should_filter_the_errors_of_the_specs_as_configured(root: Path) -> None:
    _spec_error(root)
    # by the project, out of the package directory
    (root / "lint/trivial.rpmlintrc").write_text('addFilter("use-of-RPM_SOURCE_DIR")\n')
    code, output = xcraft("lint", "trivial")
    assert code == 0, output
    assert "use-of-RPM_SOURCE_DIR" not in output
    # with the filters of its upstream rpmlintrc, and those of the project's configuration
    (root / "lint/trivial.rpmlintrc").unlink()
    (root / "base/trivial/trivial.rpmlintrc").write_text('addFilter("use-of-RPM_SOURCE_DIR")\n')
    config = root / "lint/rpmlint.toml"
    config.write_text(config.read_text().replace("Filters = [", 'Filters = [\n    "no-%check-section",'))
    code, output = xcraft("lint", "trivial")
    assert code == 0, output
    assert "use-of-RPM_SOURCE_DIR" not in output
    assert "no-%check-section" not in output


def should_fail_final_builds_when_the_packages_have_errors(root: Path) -> None:
    spec = root / "base/trivial/trivial.spec"
    local = "mkdir -p %{buildroot}/usr/local/share\necho x > %{buildroot}/usr/local/share/x\n"
    replace(spec, "%install\n", f"%install\n{local}")
    replace(spec, "%files\n", "%files\n/usr/local/share/x\n")
    # not in the spec: the development builds show it, and name the package at the end
    code, output = xcraft("build", "trivial")
    assert code == 0, output
    assert "trivial.noarch: E: dir-or-file-in-usr-local /usr/local/share/x" in output
    assert "warning: rpmlint found errors in trivial. These errors fail final builds" in output
    code, output = xcraft("lint", "trivial")
    assert code == 1, output
    assert "trivial.noarch: E: dir-or-file-in-usr-local /usr/local/share/x" in output
    # the changelog, 1.0-1, compared without the release suffix, +b1.xcpng8.99
    assert "incoherent-version-in-changelog" not in output
    # the cached development build too, with --lint
    code, output = xcraft("build", "--lint", "trivial")
    assert code == 1, output
    assert "trivial.noarch: E: dir-or-file-in-usr-local /usr/local/share/x" in output
    assert "✗ trivial: rpmlint found errors in the spec or binary RPMs" in output
    # with --lint, failing them, a release without its changelog entry shown too
    replace(spec, "Release: 1%", "Release: 2%")
    code, output = xcraft("build", "--lint", "trivial")
    assert code == 1, output
    assert "E: dir-or-file-in-usr-local" in output
    assert "W: incoherent-version-in-changelog 1.0-1" in output
    assert "✗ trivial: rpmlint found errors in the binary RPMs" in output
    # the final builds fail, not cached
    code, output = xcraft("build", "--final", "trivial")
    assert code == 1, output
    assert "E: dir-or-file-in-usr-local" in output
    assert "✗ trivial: rpmlint found errors in the binary RPMs" in output
    code, output = xcraft("lint", "--final", "trivial")
    assert code == 0, output
    assert "No builds available for these packages. Checked their specs only: trivial" in output


class _Diagnostic(BaseModel):
    model_config = ConfigDict(extra="allow")  # sent back in the context of the code actions
    severity: int
    code: str | int | None = None
    message: str = ""
    range: dict[str, JsonValue]


class _Params(BaseModel):
    diagnostics: list[_Diagnostic] = []
    edit: dict[str, JsonValue] = {}
    message: str = ""


class _Action(BaseModel):
    kind: str = ""
    title: str
    command: dict[str, JsonValue] = {}


class _Message(BaseModel):
    """A message of a language server: what the test reads of it."""

    id: int | str | None = None
    method: str | None = None
    params: _Params = _Params()
    result: JsonValue = None
    error: dict[str, JsonValue] | None = None


class _Completion(BaseModel):
    """What a completion inserts, as the editors show it."""

    label: str


class _Completions(BaseModel):
    """The completions of a language server."""

    items: list[_Completion] = []


class _Edit(BaseModel):
    range: dict[str, dict[str, int]] | None = None
    newText: str = ""  # noqa: N815, LSP's
    text: str = ""
    """The text of a change of the editor."""


class _FileChange(BaseModel):
    kind: str = ""
    uri: str = ""
    textDocument: dict[str, JsonValue] = {}  # noqa: N815
    edits: list[_Edit] = []


def _edited(text: str, edit: _Edit) -> str:
    """Return `text` with `edit`, a range of it replaced or the whole of it, of ASCII characters."""
    if edit.range is None:
        return edit.text
    lines = io.StringIO(text).readlines()  # splitlines() splits on form feeds too
    start, end = (sum(map(len, lines[: p["line"]])) + p["character"] for p in (edit.range["start"], edit.range["end"]))
    return f"{text[:start]}{edit.newText or edit.text}{text[end:]}"


class _Editor:
    """An editor running xcraft lsp in a project, with one spec open, taking the changes the server makes to it."""

    def __init__(self, root: Path, spec: Path) -> None:
        cmd = [sys.executable, "-m", "xcraft", "lsp"]
        self.server = subprocess.Popen(cmd, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert self.server.stdin
        assert self.server.stdout
        self.stdin, self.stdout = self.server.stdin, self.server.stdout
        self.spec, self.uri, self.ids, self.version = spec, spec.as_uri(), itertools.count(1), 1
        self.texts = {self.uri: spec.read_text()}
        """The texts of the files the server changed, by URI, and of the spec."""
        self.send("initialize", {"capabilities": {}}, request=True)
        self.send("initialized", {})
        document = {"uri": self.uri, "languageId": "spec", "version": self.version, "text": spec.read_text()}
        self.send("textDocument/didOpen", {"textDocument": document})

    def write(self, message: dict[str, object]) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message})
        self.stdin.write(f"Content-Length: {len(body)}\r\n\r\n{body}".encode())
        self.stdin.flush()

    def read(self) -> _Message:
        """Return the next message of the server."""
        headers = dict(line.decode().strip().split(": ", 1) for line in iter(self.stdout.readline, b"\r\n"))
        return _Message.model_validate_json(self.stdout.read(int(headers["Content-Length"])))

    def send(self, method: str, params: object, *, request: bool = False) -> _Message:
        """Send a notification, or a request, and return its response, taking the changes of the server meanwhile."""
        self.write({"method": method, "params": params} | ({"id": (id_ := next(self.ids))} if request else {}))
        while request and (message := self.read()).id != id_:
            if message.method == "workspace/applyEdit":
                self.apply(TypeAdapter(list[_FileChange]).validate_python(message.params.edit["documentChanges"]))
                self.write({"id": message.id, "result": {"applied": True}})
        return message if request else _Message()

    def diagnostics(self) -> list[_Diagnostic]:
        """Return the next diagnostics of the spec."""
        while (message := self.read()).method != "textDocument/publishDiagnostics":
            pass
        return message.params.diagnostics

    def apply(self, changes: list[_FileChange]) -> None:
        """Take the `changes` of the server: create files, or edit them, the spec as the editor has it."""
        for change in changes:
            if change.kind == "create":
                self.texts[change.uri] = ""
                continue
            uri = str(change.textDocument["uri"])
            assert change.textDocument["version"] == (self.version if uri == self.uri else None), change
            text = self.texts[uri] if uri in self.texts else Path(uri.removeprefix("file://")).read_text()
            # their ranges are those of the text before them all: from the end, for the earlier ones to stay right
            for edit in sorted(change.edits, key=lambda e: e.range["start"]["line"] if e.range else 0, reverse=True):
                text = _edited(text, edit)
            if uri == self.uri:
                self.change({"text": text})
            self.texts[uri] = text

    def change(self, *changes: dict[str, JsonValue]) -> None:
        """Change the spec, its whole text or a part of it."""
        for change in changes:
            self.texts[self.uri] = _edited(self.texts[self.uri], _Edit.model_validate(change))
        self.version += 1
        document = {"uri": self.uri, "version": self.version}
        self.send("textDocument/didChange", {"textDocument": document, "contentChanges": changes})

    def code_actions(self, *diagnostics: _Diagnostic) -> list[_Action]:
        """Return the code actions on the first line of the spec, for `diagnostics`."""
        context = {"diagnostics": [d.model_dump(mode="json", exclude_unset=True) for d in diagnostics]}
        point = {"line": 0, "character": 0}
        params = {"textDocument": {"uri": self.uri}, "range": {"start": point, "end": point}, "context": context}
        return TypeAdapter(list[_Action]).validate_python(
            self.send("textDocument/codeAction", params, request=True).result
        )

    def completion(self, line: int, character: int) -> list[str]:
        """Return the labels of the completion of the spec at `line` and `character`."""
        params = {"textDocument": {"uri": self.uri}, "position": {"line": line, "character": character}}
        result = self.send("textDocument/completion", params, request=True).result
        return [item.label for item in _Completions.model_validate(result or {}).items]

    def xcraft_actions(self) -> list[_Action]:
        return [a for a in self.code_actions() if str(a.command.get("command")).startswith("xcraft.")]

    def execute(self, action: _Action) -> _Message:
        return self.send("workspace/executeCommand", action.command, request=True)


@pytest.mark.usefixtures("me")
def should_serve_the_findings_and_the_changes_of_the_specs_to_the_editors(root: Path) -> None:
    spec = _spec_error(root)
    replace(spec, 'echo "hello"', "echo $HOME")  # not quoted, for ShellCheck
    editor = _Editor(root, spec)
    # the findings of xcraft lint --spec, as the spec is typed, and those of ShellCheck
    found = editor.diagnostics()
    assert "SC2086" in [d.code for d in found], found
    [diagnostic] = [d for d in found if d.severity == 1]  # the errors
    assert (diagnostic.code, diagnostic.range["start"]) == ("use-of-RPM_SOURCE_DIR", {"line": 15, "character": 0}), (
        diagnostic
    )
    # filtered in lint/<package>.rpmlintrc
    fix = next(a for a in editor.code_actions(diagnostic) if a.kind == "quickfix")
    assert fix.title == "Suppress use-of-RPM_SOURCE_DIR in trivial.rpmlintrc", fix
    editor.execute(fix)
    assert 'addFilter("use-of-RPM_SOURCE_DIR")' in (root / "lint/trivial.rpmlintrc").read_text()
    # linted again, without it
    assert all(d.severity != 1 for d in editor.diagnostics())
    manifest = root / "base/trivial/sources"
    on_disk = spec.read_text(), manifest.read_text()
    # the release bumped, by xcraft only
    assert not [a for a in editor.code_actions() if a.title.startswith(("Bump the release to", "Update to"))]
    [bump] = editor.xcraft_actions()
    assert bump.title == "Bump the release of trivial", bump
    assert editor.execute(bump).error is None
    assert "Release: 2%{?dist}" in editor.texts[editor.uri]
    assert "Me <me@example.com> - 1.0-2\n-\n\n* Mon Jul 10 2026" in editor.texts[editor.uri]
    # updated to the version typed, with the archive of its Source0, which the editor added
    (root.parent / "trivial-1.1.tar.gz").write_text("archive")
    source = f"Source0: file://{root.parent}/%{{name}}-%{{version}}.tar.gz\n"
    editor.change({"range": {"start": {"line": 3, "character": 0}, "end": {"line": 3, "character": 0}}, "text": source})
    editor.change({"range": {"start": {"line": 1, "character": 9}, "end": {"line": 1, "character": 12}}, "text": "1.1"})
    [update] = editor.xcraft_actions()
    assert update.title == "Update trivial to 1.1", update
    assert editor.execute(update).error is None
    assert f"Version: 1.1\nRelease: 1%{{?dist}}\n{source}" in editor.texts[editor.uri]
    assert "- 1.1-1\n- Update to 1.1\n" in editor.texts[editor.uri]
    assert "trivial-1.1.tar.gz" in editor.texts[manifest.as_uri()]
    # the conflicts of two bumps resolved
    base = editor.texts[editor.uri]

    def bumped(who: str) -> str:
        entry = f"* Tue Dec 15 2026 {who} <{who.lower()}@example.com> - 1.1-2\n- {who}\n\n"
        return base.replace("Release: 1%", "Release: 2%").replace("%changelog\n", f"%changelog\n{entry}")

    conflict = f"<<<<<<< ours\n{bumped('Ours')}||||||| base\n{base}=======\n{bumped('Theirs')}>>>>>>> theirs\n"
    editor.change({"text": conflict})
    [resolve] = editor.xcraft_actions()
    assert resolve.title == "Resolve release and changelog conflicts in trivial", resolve
    assert editor.execute(resolve).error is None
    assert "<<<<<<<" not in editor.texts[editor.uri]
    assert "Release: 3%{?dist}" in editor.texts[editor.uri]
    # the dependencies completed with the upstream packages, once xcraft listed them
    editor.change(
        {
            "range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 0}},
            "text": "Requires: toyru\n",
        }
    )
    listed = packages_file(Project.find()).with_suffix(".key")
    deadline = time.monotonic() + 300
    while not listed.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    # toyrun, not locked yet, in its latest version, which has toyrun-bin
    assert editor.completion(1, 15) == ["toyrun", "toyrun-bin"]
    # all in the editor, for it to save them
    assert (spec.read_text(), manifest.read_text()) == on_disk
    editor.send("shutdown", None, request=True)
    editor.send("exit", None)
    assert editor.server.wait(timeout=30) == 0


def should_edit_only_the_lines_that_change_for_the_editors() -> None:
    # a form feed and a line separator of Unicode, which end no line for the editors
    lines = "a\fform feed, a\u2028separator\n" + "".join(f"line {i}\n" for i in range(1, 20))
    old = f"Release: 1\n{lines}%changelog\n- old"
    new = f"Release: 3\n{lines}%changelog\n- old\n- new"
    edits = [_Edit.model_validate(e) for e in _edits(old, new)]
    # the release and the changelog apart, the lines between them untouched
    assert [(e.range, e.newText) for e in edits] == [
        ({"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 0}}, "Release: 3\n"),
        ({"start": {"line": 22, "character": 0}, "end": {"line": 22, "character": 5}}, "- old\n- new"),
    ], edits
    text = old
    for edit in reversed(edits):
        text = _edited(text, edit)
    assert text == new
    assert _edits(new, new) == []


def should_tell_the_editors_why_the_specs_cannot_be_linted(root: Path) -> None:
    # the lint image can't be made from a broken lock
    (root / "xcraft.lock").write_text("[sources\n")
    spec = root / "base/trivial/trivial.spec"
    editor = _Editor(root, spec)
    [diagnostic] = editor.diagnostics()
    assert diagnostic.message.startswith("specls is not running: xcraft.lock contains invalid TOML"), diagnostic
    # xcraft's actions still offered
    assert [a.title for a in editor.xcraft_actions()] == ["Bump the release of trivial"]
    editor.send("shutdown", None, request=True)
    editor.send("exit", None)
    assert editor.server.wait(timeout=30) == 0


def should_fail_to_lint_specs_that_cannot_be_parsed(root: Path) -> None:
    (root / "base/trivial/trivial.spec").write_text("%if\n")
    code, output = xcraft("lint", "trivial")
    assert code == 1, output
    assert "These specs could not be parsed: trivial" in output
    assert "No errors found" not in output


def should_fail_the_rpmlint_runs_that_end_without_a_status(tmp_path: Path) -> None:
    # the shell of the first run killed before it writes its status: shown as failed, rather than waited for forever
    out = f"{tmp_path}/trivial"
    script = [
        _RUN, "(", f"lint {out}.0 sh -c 'kill -KILL $PPID'", f"lint {out}.1 sh -c 'echo found; exit 64'", "wait", ") &",
        "launcher=$!", f"show {out} {out}.0 {out}.1", "wait",
    ]  # fmt: skip
    shown = subprocess.run(["bash", "-c", "\n".join(script)], capture_output=True, text=True, timeout=60, check=True)
    assert shown.stdout.splitlines() == ["rpmlint ended without a status", "found"]
    assert (tmp_path / "trivial.status").read_text() == "125\n"
