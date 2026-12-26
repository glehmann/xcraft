"""Write as JSON what xcraft needs of the specs of packages, parsed for a target architecture.

Run in the build environment, with the rpm python API: ``parse.py <output> <target> <spec>...``, the target like
``aarch64-linux``, like rpmbuild --target, the packages named after the directories of their specs.
"""

import itertools
import json
import pathlib
import subprocess
import sys

import rpm
from rpmdeps import deps  # next to it, in /xcraft

PATCH = 2
"""The kind of the patches in the sources of a spec, after 1, of the sources."""
SCMS = ("patch", "gendiff", "git", "git_am", "quilt", "hg", "bzr")
"""The ways rpm applies patches, of %autosetup -S."""
MARKER = "XCRAFTAUTOREV"
"""What %autorev, the release suffix of the builds, is when parsing the specs to find the names it is in."""


def _load(spec_file: str, target: str, autorev: str | None = None) -> rpm.spec:
    """Return the spec parsed for `target`, from the configuration of rpm without the macros xcraft.toml undefines, with
    %autorev as `autorev`, if given.
    """
    pkg_dir = pathlib.Path(spec_file).parent
    rpm.reloadConfig(target)
    for macro in pathlib.Path("/etc/xcraft/undefined.list").read_text().split():
        rpm.delMacro(macro)
    rpm.addMacro("_sourcedir", str(pkg_dir))
    rpm.addMacro("_specdir", str(pkg_dir))
    if autorev is not None:
        rpm.addMacro("autorev", autorev)
    return rpm.spec(spec_file)


def _autorev_names(spec_file: str, target: str) -> list[str]:
    """Return the names of the binary packages of a spec, with %{autorev} where the release suffix of the builds goes,
    for those named after their release, and nothing for the others.
    """
    spec = _load(spec_file, target, MARKER)
    names = [p.header[rpm.RPMTAG_NAME] for p in spec.packages if p.fileList is not None]
    return [name.replace(MARKER, "%{autorev}") if MARKER in name else "" for name in names]


def _excluded(spec: rpm.spec, target: str) -> bool:
    """Return whether the ExclusiveArch or ExcludeArch of `spec` exclude the architecture of `target`, like rpmbuild."""
    arch, header = target.split("-", 1)[0], spec.sourceHeader
    exclusive = header[rpm.RPMTAG_EXCLUSIVEARCH]
    return arch in header[rpm.RPMTAG_EXCLUDEARCH] or (bool(exclusive) and arch not in exclusive)


def _applied(spec: rpm.spec, pkg_dir: pathlib.Path) -> list[str]:
    """Return the patch filenames whose pipelines in the expanded %prep of `spec` match the form rpm emits for
    %autosetup and %autopatch. A hand-written pipeline with the same form also counts; this check does not verify what
    it does when run.
    """
    appliers = {word for scm in SCMS for word in rpm.expandMacro(f"%{{__scm_apply_{scm}}}").split()[:1]}
    piped = {
        line.rstrip().removesuffix(" |")
        for line, command in itertools.pairwise((spec.prep or "").splitlines())
        if line.rstrip().endswith(" |") and set(command.split()[:1]) & appliers
    }
    patches = (pathlib.Path(patch).name for patch, _, kind in spec.sources if kind == PATCH)
    return [name for name in patches if rpm.expandMacro(f"%{{uncompress:{pkg_dir / name}}}") in piped]


def _errors(output: str) -> str:
    """Return the errors in the `output` of rpmspec, without their error: prefix, which xcraft shows itself, nor the
    warnings and the last error, which only says that the spec could not be parsed.
    """
    lines = (line for line in output.splitlines() if not line.startswith(("warning: ", "error: query of specfile ")))
    return "\n".join(line.removeprefix("error: ") for line in lines).strip()


def parse(spec_file: str, target: str) -> dict[str, object]:
    """Return the binary packages, BuildRequires, %dist and sources of a spec, whether it excludes the architecture, or
    why it cannot be parsed.
    """
    pkg_dir = pathlib.Path(spec_file).parent
    try:
        spec = _load(spec_file, target)
    except ValueError:
        # parse again with rpmspec, to get the error message
        cmd = ["rpmspec", "--target", target, "-D", f"_sourcedir {pkg_dir}", "-q", spec_file]
        return {
            "error": _errors(subprocess.run(cmd, capture_output=True, text=True, check=False).stderr)
            or "cannot parse spec"
        }
    parsed = {
        "version": spec.sourceHeader[rpm.RPMTAG_VERSION],
        "binaries": [
            {
                "name": h[rpm.RPMTAG_NAME],
                "evr": h[rpm.RPMTAG_EVR],
                "arch": h[rpm.RPMTAG_ARCH],
                "provides": deps(h, rpm.RPMTAG_PROVIDENAME),
                "requires": deps(h, rpm.RPMTAG_REQUIRENAME),
                "recommends": deps(h, rpm.RPMTAG_RECOMMENDNAME),
                "supplements": deps(h, rpm.RPMTAG_SUPPLEMENTNAME),
                "conflicts": deps(h, rpm.RPMTAG_CONFLICTNAME),
                "obsoletes": deps(h, rpm.RPMTAG_OBSOLETENAME),
            }
            # those without %files are not built
            for h in (p.header for p in spec.packages if p.fileList is not None)
        ],
        "buildrequires": deps(spec.sourceHeader, rpm.RPMTAG_REQUIRENAME),
        "dist": rpm.expandMacro("%{?dist}"),
        "source0": next((source for source, n, kind in spec.sources if kind == 1 and n == 0), ""),
        "sources": [source for source, n, kind in sorted(spec.sources, key=lambda s: s[1]) if kind == 1],
        "excluded": _excluded(spec, target),
        "applied": _applied(spec, pkg_dir),
    }
    # parsed again, from the start
    for binary, autorev_name in zip(parsed["binaries"], _autorev_names(spec_file, target), strict=True):
        binary["autorev_name"] = autorev_name
    return parsed


def main() -> None:
    """Parse the specs of the command line."""
    output, target, *specs = sys.argv[1:]
    pathlib.Path(output).write_text(json.dumps({pathlib.Path(s).parent.name: parse(s, target) for s in specs}))


if __name__ == "__main__":
    main()
