"""Package metadata, extracted from the specs by rpm, all in one container, so that macros expand and conditionals
evaluate as in a build: natively, for the target architecture, like rpmbuild --target. Cached until a package directory
or the image changes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from xcraft.buildenv import container
from xcraft.buildenv.container import BUILDENV, built_image, image_tag
from xcraft.packages import Package

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from xcraft.project import Project


_SCRIPTS = [(BUILDENV / script).read_text() for script in ("parse.py", "rpmdeps.py")]
"""The parser of the specs, in the cache key of what it parsed."""
_FORMAT = 2
"""The version of how the specs are parsed, in the keys of their cache: changed with it, to parse them again."""


_Packages = TypeAdapter(dict[str, Package])


def main_spec(pkg_dir: Path) -> Path:
    """Return the spec of a package: <name>.spec, or its only spec. Other specs are sources of the main one."""
    if (spec := pkg_dir / f"{pkg_dir.name}.spec").exists():
        return spec
    if len(specs := list(pkg_dir.glob("*.spec"))) == 1:
        return specs[0]
    msg = f"Missing spec file: {pkg_dir.name}/{pkg_dir.name}.spec" + (
        ". Multiple other specs found. The main spec is ambiguous." if specs else ""
    )
    raise RuntimeError(msg)


STAGED_TIME = 315532800
"""The modification time of the files of the build trees: 1980-01-01, the earliest zip archives have."""


def hash_dir(
    path: Path,
    root: Path | None = None,
    stage: Callable[[str, bytes, bool], None] | None = None,
    texts: dict[Path, str] | None = None,
) -> str:
    """Return a hash of the files in `path`, except its origin file. Each file is also given to `stage`, with its
    content and whether it is executable, so the build trees get exactly what was hashed. A file in `texts`, by resolved
    path, has its text there rather than on disk, like a spec being changed in an editor.

    Like git, the hash covers the paths, the contents, and whether the owners may run the files: the rest of the modes
    depends on the umask and the mounts. A symbolic link counts as the file it points to, which must be in `root`. The
    empty directories are left out.
    """
    h = hashlib.sha256()
    for file in sorted(p for p in path.rglob("*") if p.is_symlink() or (p.is_file() and p != path / "origin")):
        target = file.resolve()
        if file.is_symlink() and not (target.is_file() and target.is_relative_to((root or path).resolve())):
            msg = f"{file} is a link to {target}, but links may only point to files of {root or path}"
            raise ValueError(msg)
        data = texts[target].encode() if texts and target in texts else target.read_bytes()
        executable = bool(target.stat().st_mode & stat.S_IXUSR)
        h.update(f"{file.relative_to(path)}\0{executable}\0".encode())
        h.update(hashlib.sha256(data).digest())
        if stage:
            stage(file.relative_to(path).as_posix(), data, executable)
    return h.hexdigest()


def _rpm_target(arch: str) -> str:
    return f"{arch.removesuffix('_v2')}-linux"


_read: set[Path] = set()
"""The cached metadata of the specs read by this process, by file."""


def parse(project: Project, dirs: list[Path], texts: dict[Path, str] | None = None) -> dict[str, Package]:
    """Return the metadata of the packages of `dirs`, by name, for the architecture of `project`: those of the other
    platforms are parsed in the same container, as they are needed next. The files of `texts` have their text there,
    see hash_dir().
    """
    # where they are too: their specs may expand their paths, like %{_sourcedir}
    hashes = [(d.relative_to(project.root).as_posix(), hash_dir(d, project.root, texts=texts)) for d in dirs]
    native = project.on_host()

    def cached(arch: str) -> Path:
        key = json.dumps([_FORMAT, *_SCRIPTS, image_tag(native), _rpm_target(arch), *hashes])
        return project.state / "cache/specs" / arch / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    if not cached(project.arch).exists():
        built_image(native)
        with project.tmp_dir("specs") as work:
            # parsed from a copy of the directories made from the reads of their hashes, which a later edit, even
            # undone, cannot change
            copy = work / "project"

            def staging(pkg_dir: Path) -> Callable[[str, bytes, bool], None]:
                def stage(path: str, data: bytes, executable: bool) -> None:  # noqa: FBT001, as hash_dir() gives them
                    (dest := copy / pkg_dir.relative_to(project.root) / path).parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                    dest.chmod(0o755 if executable else 0o644)

                return stage

            hashes = [
                (d.relative_to(project.root).as_posix(), hash_dir(d, project.root, staging(d), texts)) for d in dirs
            ]
            arches = [
                a
                for a in dict.fromkeys([project.arch, *(p.arch for p in project.all_platforms())])
                if not cached(a).exists()
            ]
            specs = shlex.join(
                f"/project/{main_spec(copy / d.relative_to(project.root)).relative_to(copy)}" for d in dirs
            )
            container.run(
                native,
                "specs",
                " && ".join(f"python3 /xcraft/parse.py /work/{a}.json {_rpm_target(a)} {specs}" for a in arches),
                volumes=[f"{copy}:/project:ro", f"{work}:/work"],
                show="parsing the specs",
            )
            for arch in arches:
                cached(arch).parent.mkdir(parents=True, exist_ok=True)
                (work / f"{arch}.json").rename(cached(arch))
    cache = cached(project.arch)
    _read.add(cache)
    os.utime(cache)  # used, see xcraft clean --keep-days
    packages = _Packages.validate_json(cache.read_bytes())
    for name, package in packages.items():
        package.name = name
    return packages


def load_packages(project: Project, texts: dict[Path, str] | None = None) -> dict[str, Package]:
    """Return the metadata of all the packages, by name, with the files of `texts`, see parse(), or raise when two have
    a binary package of the same name, which would make their records ambiguous.
    """
    packages = parse(project, list(project.package_dirs.values()), texts)
    owners: dict[str, list[str]] = {}
    for name, package in packages.items():
        for b in package.binaries:
            owners.setdefault(b.name, []).append(name)
    if shared := sorted(f"{b} ({', '.join(names)})" for b, names in owners.items() if len(names) > 1):
        msg = f"several packages make the same binary packages for {project.arch}: {'; '.join(shared)}"
        raise RuntimeError(msg)
    return packages


def specs_read() -> set[Path]:
    """Return the files of the cached metadata of the specs this process read: those of the specs as they are."""
    return set(_read)
