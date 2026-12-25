"""Run Fedora's rpmlint in one native container, once per file, in parallel, to isolate filters. Keep imported specs
intact: lint/rpmlint.toml applies to all packages and lint/<package>.rpmlintrc follows the upstream filters.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text

from xcraft import process
from xcraft.buildenv import container
from xcraft.buildenv.container import side_image
from xcraft.display import activity, console, messages, tagged
from xcraft.packages import is_debug
from xcraft.packaging.specs import main_spec
from xcraft.project import write_atomically

if TYPE_CHECKING:
    from rich.console import Console

    from xcraft.project import Project

LINT_DIR = "lint"

_FINDING = re.compile(r"([^\s:]+)(:\d+)?(: [EW]: .*)")
"""A line of what rpmlint found: an error or a warning, after the package, or the name of the spec and its line."""

_RPM_LINE = re.compile(r"\bline (\d+): ")
"""The line of the spec an error of rpm gives, in the message of rpmlint's specfile-error."""


def _line(spec: Path, finding: str) -> str:
    """Return the line of `spec`, :<number>, of `finding`, an rpmlint error without one, for the editors: the line rpm's
    error gives, or the one of the changelog entry it ends with, if any.
    """
    if match := _RPM_LINE.search(finding):
        return f":{match[1]}"
    lines = [line.strip().removeprefix("*").lstrip() for line in spec.read_text(errors="replace").split("\n")]
    found = next((i for i, line in enumerate(lines, 1) if line and finding.endswith(f": {line}")), None)
    return f":{found}" if found else ""


def spec(project: Project, name: str) -> Path:
    """Return the spec of `name`."""
    return main_spec(project.package_dirs[name])


def binaries(rpms: Path) -> list[Path]:
    """Return the binary packages in the directory `rpms`, of a build, but the debug ones, long to lint for little."""
    return sorted(p for p in rpms.rglob("*.rpm") if not is_debug(p.name.rsplit("-", 2)[0]))


_CONFIG = r"""ReleaseExtension = '\+b\d.*$'
Checks = ["BuildDirectoryCheck", "BuildIdCheck", "KernelModulesCheck"]
"""
"""The configuration of all the projects: the changelog compared with the version-release without %{autorev}, which the
changelogs do not have, and xcraft's checks, see container.RPMLINT_CHECKS."""

_FILTERS = 'addFilter(": E: unknown-key ")\n'
"""The filters of all the packages: the signatures of the builds, by keys rpmlint does not have, which xcraft checks."""


def _config_dir(project: Project, directory: Path, *, linked: bool = False) -> None:
    """Write the configuration of all the packages, xcraft's and the project's, into `directory`, as rpmlint takes one
    -c: its files load in no given order. The project's is `linked` rather than copied, to follow its changes.
    """
    directory.mkdir(parents=True, exist_ok=True)
    write_atomically(directory / "xcraft.toml", _CONFIG)
    (directory / "rpmlint.toml").unlink(missing_ok=True)
    if (config := project.root / LINT_DIR / "rpmlint.toml").exists():
        if linked:
            (directory / "rpmlint.toml").symlink_to(config)
        else:
            write_atomically(directory / "rpmlint.toml", config.read_text())


def _rpmlintrc(project: Project, name: str) -> str:
    """Return the filters of the package `name`: xcraft's, those of its upstream rpmlintrc files, then the project's."""
    files = [*sorted(project.package_dirs[name].glob("*rpmlintrc")), project.root / LINT_DIR / f"{name}.rpmlintrc"]
    return _FILTERS + "".join(f.read_text() + "\n" for f in files if f.is_file())


_MARK = "@@xcraft-lint "
"""The line of the script before the output of rpmlint for a package, with its name."""


_RUN = r"""lint() {
    out=$1; shift
    while [ "$(jobs -rp | wc -l)" -ge "$(nproc)" ]; do wait -n; done
    { "$@" > "$out.out" 2>&1; echo $? > "$out.tmp"; mv "$out.tmp" "$out.status"; } &
}
show() {
    name=$1; shift; status=0
    for out; do
        until [ -e "$out.status" ] || ! kill -0 "$launcher" 2> /dev/null; do sleep 0.1; done
        s=$(cat "$out.status" 2> /dev/null) || { s=125; echo "rpmlint ended without a status" >> "$out.out"; }
        cat "$out.out" >> "$name.out" && cat "$out.out"
        case $s in 0) ;; 64|66) [ "$status" = 0 ] && status=$s ;; *) status=$s ;; esac
    done
    echo "$status" > "$name.status"
}"""
"""The functions of the lint script: lint runs an rpmlint in the background, once fewer run than the processors, and
show shows the outputs of the rpmlint runs of a package in order, as they end, and gives the package its status: that of
a failure to run rpmlint, or else of the errors. An rpmlint without a status once the launcher, which waits for them
all, ended, failed to run."""


def _shown(path: Path) -> str:
    return str(path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path)


def findings(
    project: Project, files: dict[str, list[Path]], *, show: str, tag: bool = True, width: int = 0
) -> dict[str, bool]:
    """Return whether rpmlint finds errors in the `files` of each package, its spec or its binary packages, or fails,
    showing `show` while it runs, and its findings as they come, after the name of the package padded to `width`, unless
    not `tag`, like for the editors.
    """
    native = project.on_host()
    image = side_image(native, "lint")
    mounts = {d: f"/in/{i}" for i, d in enumerate(sorted({f.parent for paths in files.values() for f in paths}))}
    specs = {f.name: f for paths in files.values() for f in paths if f.suffix == ".spec"}
    with project.tmp_dir("lint") as work, activity(show) as progress:
        _config_dir(project, work / "config")
        # one rpmlint per file, in the background, as many at once as processors, and their outputs shown in order
        runs, shows = [_RUN, "("], []
        for i, (name, paths) in enumerate(files.items(), 1):
            (work / f"{name}.rpmlintrc").write_text(_rpmlintrc(project, name))
            cmd = ["rpmlint", "--ignore-unused-rpmlintrc", "-r", f"/work/{name}.rpmlintrc", "-c", "/work/config"]
            outs = [f"/work/{name}.{j}" for j in range(len(paths))]
            runs += [
                f"lint /work/{name}.{j} {shlex.join([*cmd, f'{mounts[f.parent]}/{f.name}'])}"
                for j, f in enumerate(paths)
            ]
            shows.append(f"echo {shlex.quote(f'{_MARK}{name} ({i}/{len(files)})')}")
            shows.append(f"show /work/{name} {shlex.join(outs)}")
        # in a file, as the arguments of a command are limited, and the commands of many packages are not
        write_atomically(work / "lint.sh", "\n".join([*runs, "wait", ") &", "launcher=$!", *shows, "wait", ""]))

        width, shown = width or max(map(len, files), default=0), tagged("", 0, _out())

        def on_line(line: str) -> None:
            nonlocal shown
            if line.startswith(_MARK):
                progress(current := line.removeprefix(_MARK))
                # after the name of the package, like the warnings of the builds
                shown = tagged(current.rsplit(" (", 1)[0] if tag else "", width, _out())
            elif match := _FINDING.match(line.rstrip("\n")):
                spec = specs.get(match[1])
                shown(f"{_shown(spec)}{match[2] or _line(spec, match[3])}{match[3]}" if spec else match[0])

        container.run(
            native,
            "lint",
            "bash /work/lint.sh",
            volumes=[f"{work}:/work", *(f"{d}:{m}:ro" for d, m in mounts.items())],
            on_line=on_line,
            image=image,
        )
        return {name: _failed(work, name) for name in files}


SPEC_DOC = Path("/usr/share/doc/rpm/spec.md")
"""rpm's manual of the specs, for specls's hovers: on the host, as the images are installed without documentation."""


def packages_file(project: Project) -> Path:
    """Return the file of the upstream packages of the architecture of the host, with which specls completes the
    dependencies, see resolution.write_packages().
    """
    return project.state / "lsp/packages" / project.on_host().arch


def specls_command(project: Project) -> list[str]:
    """Return the command running specls, the language server of the specs, on stdin and stdout, in the lint image.

    The project is mounted read-only at its path, for the paths of the editor to be those of the container, but lint/,
    where specls adds the filters of suppressed findings, and the copies of the macro files of the image, in
    .xcraft/lsp/macros/, for the editor to open their definitions. specls reads the upstream packages in
    .xcraft/lsp/packages/, see packages_file(), again when they change. The changelog entries are those of git's user.

    XCRAFT_SPECLS is the path of a static binary of specls to run in place of the one of the image, to test it.
    """
    native = project.on_host()
    image = side_image(native, "lint")
    _config_dir(project, (lsp := project.state / "lsp") / "config", linked=True)
    (macros := lsp / "macros").mkdir(parents=True, exist_ok=True)
    (packages := packages_file(project)).parent.mkdir(exist_ok=True)
    (lint := project.root / LINT_DIR).mkdir(exist_ok=True)
    args = ["--linter", "rpmlint", "--rpmlint-config", str(lsp / "config")]
    args += ["--rpmlintrc-dir", str(lint), "--macro-cache", str(macros), "--packages", str(packages)]
    # xcraft offers its own bump actions, which also update the manifest of the sources.
    args += ["--no-bump"]
    # The lint image has no ShellCheck, which specls would report as missing at each start.
    args += ["--no-shellcheck"]
    args += ["--spec-doc", str(SPEC_DOC)] if SPEC_DOC.exists() else []
    volumes = [f"{project.root}:{project.root}:ro", f"{lint}:{lint}", f"{macros}:{macros}"]
    volumes += [f"{packages.parent}:{packages.parent}:ro"]
    volumes += [f"{SPEC_DOC}:{SPEC_DOC}:ro"] if SPEC_DOC.exists() else []
    volumes += [f"{specls}:/usr/local/bin/specls:ro"] if (specls := os.environ.get("XCRAFT_SPECLS")) else []
    name, email = (
        process.run(["git", "-C", str(project.root), "config", k], check=False, capture=True).stdout.strip()
        for k in ("user.name", "user.email")
    )
    packager = f"%packager {name} <{email}>\n" if name and email else ""
    script = f"printf %s {shlex.quote(packager)} > ~/.rpmmacros && exec {shlex.join(['specls', *args])}"
    return [
        "podman", "run", "--rm", "--interactive", "--platform", native.platform, "--userns=keep-id:uid=1000,gid=1000",
        "--security-opt", "label=disable", "--network", "none", *(a for v in volumes for a in ("--volume", v)),
        image, "bash", "-c", script,
    ]  # fmt: skip


def _out() -> Console:
    """Return the console of the findings: the messages' when both are the terminal, to show above the progress, which
    other consoles would overwrite.
    """
    return messages if messages.is_interactive and console.is_interactive else console


def _failed(work: Path, name: str) -> bool:
    """Return whether rpmlint found errors for `name`, from its output and status in `work`: 64 for errors, 66 for a
    badness over the threshold, and others when it could not run, whose output is shown.
    """
    if (status := int((work / f"{name}.status").read_text())) not in (0, 64, 66):
        lines = (work / f"{name}.out").read_text().splitlines()[-20:]
        _out().print(Text("\n".join([f"rpmlint failed for {name}:", *lines]), style="red"))
    return status != 0
