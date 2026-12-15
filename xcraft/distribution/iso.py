"""The installation ISO, made from a snapshot of the distribution, with the hook of the project, iso/hook. Its
repository is the closure of the [iso] packages, and install.img, the installer's root filesystem, is installed from the
snapshot too.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import json
import os
import shlex
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field
from rich.markup import escape

from xcraft.buildenv import container, resolution
from xcraft.buildenv.buildlock import load_builds
from xcraft.buildenv.lock import load_lock
from xcraft.buildenv.pinned import REPO_ID
from xcraft.builds import buildid, buildkey, devbuilds
from xcraft.builds.cache import BuildError
from xcraft.display import activity, console, warn
from xcraft.distribution import publish
from xcraft.process import changes, code_hash, sha256_of
from xcraft.project import INTERNAL
from xcraft.signing import Signer, SigningError, key_paths, key_signer, signed_by, signer_key_file
from xcraft.storage import pages, remote, trees

if TYPE_CHECKING:
    from xcraft.project import Project, Remote


def install_tools(arch: str) -> str:
    """Return the command installing the tools making the ISO of `arch`, from the pinned packages only."""
    return (
        f"{container.DNF_LOCK} dnf -q -y --disablerepo='*' --enablerepo={REPO_ID} --setopt=install_weak_deps=False "
        "install " + " ".join(resolution.iso_tools(arch))
    )


SIGNATURE = "image.iso.asc"
"""The detached signature of a cached ISO, by the key of its snapshot, made with it."""
REPOSITORY = "repository"
"""The files of the root of a cached full ISO that the installer reads in a network repository too, see
_copy_repository_files().
"""


def _copy_repository_files(tree: Path, dest: Path) -> None:
    """Copy to `dest` the files of the root of the ISO `tree` that the installer reads in a network repository too:
    .treeinfo, and the keys it names, of the packages and the metadata. None without .treeinfo, like in a netinstall
    ISO.
    """
    if not (info := tree / ".treeinfo").exists():
        return
    parsed = configparser.ConfigParser(interpolation=None)
    parsed.read_string(info.read_text())
    for name in [".treeinfo", *(parsed["keys"].values() if parsed.has_section("keys") else [])]:
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tree / name, dest / name)


@dataclass(frozen=True, kw_only=True)
class IsoRequest:
    """The options for an ISO of the checkout, see checkout_iso()."""

    netinstall: bool = False
    volid: str | None = None
    signer: Signer | None = None
    dev: str | None = None
    nocheck: bool = False
    published: bool = False
    only: tuple[str, ...] | None = None

    @property
    def keep(self) -> bool:
        """Whether to keep build signatures, even if all the requested builds turn out to be final."""
        return self.dev is not None

    def effective_dev(self, project: Project) -> str | None:
        """Return the development identity only when some builds use it."""
        return self.dev if dev_suffixes(project, self.dev) else None

    def skip_tests(self, effective: str | None) -> bool:
        """Return whether to skip %check. Final builds always run it, even in a development ISO."""
        return self.nocheck and effective is not None

    def key(self, project: Project, effective: str | None, partial: dict[str, str] | None = None) -> str:
        """Return the key for the effective development identity and selected builds."""
        return iso_key(
            project,
            netinstall=self.netinstall,
            volid=self.volid,
            signer=self.signer,
            dev=effective,
            nocheck=self.skip_tests(effective),
            keep=self.keep,
            partial=partial,
        )


class Image(BaseModel):
    """A cached ISO: its SHA-256."""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _templates_hash(project: Project) -> str:
    """Return the hash of the templates of the ISO: their files, whether they are executable, which gives their modes in
    the ISO, and the targets of their links, like the units masked by links to /dev/null.
    """
    root = project.root / "iso"
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            digest.update(f"{path.relative_to(root)}\0link\0{path.readlink()}\0".encode())
        elif path.is_file():
            digest.update(f"{path.relative_to(root)}\0file\0{bool(path.stat().st_mode & 0o111)}\0".encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def dev_suffixes(project: Project, dev: str | None) -> dict[str, str]:
    """Return the release suffixes of the development builds `dev` of the ISO of the checkout: empty when they are all
    final ones, read then without preparing the lock.
    """
    if not dev or buildid.final_only(project):
        return {}
    resolution.prepare(project)
    return devbuilds.dev_keys(project, dev)[1]


def iso_key(
    project: Project,
    *,
    netinstall: bool,
    volid: str | None,
    signer: Signer | None,
    dev: str | None = None,
    nocheck: bool = False,
    keep: bool = False,
    partial: dict[str, str] | None = None,
) -> str:
    """Return the key of the ISO of the checkout: what it is made of, see checkout_iso() for the arguments; of a partial
    one with the keys of its builds, `partial`. Read without the secret key of `signer`, and without containers but for
    the development builds.
    """
    lock, builds = load_lock(project), load_builds(project)
    config = project.config.model_dump(
        exclude={
            **dict.fromkeys(("remote", "logo", "import_", "sign", "ccache_size", "same_version", "publish"), True),
            "iso": {"unattended"},
        }
    )
    config["extra"] = project.config.publish.extra
    data = [
        project.platform,
        config,
        buildkey.directories(project),
        buildkey.recipe(project),
        # all of the locks, which the build keys cover on all the architectures, read as they are, before prepare():
        # the numbers of the builds, in their releases, and the reuses of builds too
        builds.model_dump(mode="json"),
        lock.model_dump(mode="json"),
        _templates_hash(project),
        code_hash(Path(__file__).parent.parent),  # all of xcraft, rather than a list easy to get incomplete
        netinstall,
        volid,
        signer.key.upper() if signer else None,
    ]
    if suffixes := dev_suffixes(project, dev):  # but the keys of the ISOs of final builds
        data.append(suffixes)
    if nocheck:  # but the keys of the others
        data.append("nocheck")
    if keep:  # but the keys of the ISOs of final mode
        data.append("as built")
    if partial is not None:  # but the keys of the ISOs of the checkout
        data.append({"partial": partial})
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def iso_inputs(project: Project, *, signer: Signer | None, dev: str | None = None) -> dict[str, str]:
    """Return the keys of the full and netinstall ISOs of a snapshot of the checkout, by architecture and variant."""
    full, netinstall = _snapshot_iso_keys(project, signer=signer, dev=dev)
    return {f"{project.arch}/full": full, f"{project.arch}/netinstall": netinstall}


def _id_of(keys: list[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(keys)).encode()).hexdigest()[:6]


def iso_id(project: Project, *, signer: Signer | None) -> str:
    """Return the identifier of the ISOs of the checkout, the same for all the architectures and variants: the beginning
    of a hash of their keys.
    """
    return _id_of([key for p in project.all_platforms() for key in _snapshot_iso_keys(p, signer=signer, dev=None)])


def iso_name(
    project: Project,
    *,
    netinstall: bool,
    signer: Signer | None,
    dev: str | None = None,
    partial: bool = False,
    ident: str | None = None,
) -> str:
    """Return the file name of an ISO of the checkout: the name and version of the distribution, the identifier `ident`,
    or the checkout's, the one of the development builds `dev`, and the architecture.
    """
    iso, ident = project.config.iso, f"{ident or iso_id(project, signer=signer)}{f'.{dev}' if dev else ''}"
    variant = f"{'-netinstall' if netinstall else ''}{'-partial' if partial else ''}"
    return f"{iso.name}-{iso.version}-{ident}-{project.arch}{variant}.iso"


def cached_iso(project: Project, key: str) -> Path:
    """Return the directory of the cached ISO of `key`."""
    return project.state / "cache/isos" / project.arch / key


ISOS = f"{INTERNAL}/isos"
"""The ISOs pushed in the remote storage, a tree by architecture and key, see iso_path()."""


def iso_path(project: Project, key: str) -> str:
    """Return the path of the tree of the ISO of `key` in the remote storage."""
    return f"{ISOS}/{project.arch}/{key}"


def _cached(tree: Path) -> bool:
    """Return whether the cached ISO `tree` is there with its metadata: one without is removed, to fetch or make it
    again.
    """
    if (tree / "image.iso").is_file() and (tree / "image.json").is_file():
        return True
    shutil.rmtree(tree, ignore_errors=True)
    return False


def _verified_image(tree: Path) -> Image:
    image = Image.model_validate_json((tree / "image.json").read_text())
    if sha256_of(tree / "image.iso") != image.sha256:
        msg = f"cached ISO does not match its SHA-256: {tree}"
        raise RuntimeError(msg)
    return image


def _check_signature(tree: Path, signer: Signer, public_key: str | None = None) -> None:
    """Raise unless the cached ISO `tree` has a valid detached signature by `signer`."""
    public_key = public_key or signer.public_key()
    if not ((tree / SIGNATURE).exists() and signed_by(public_key, signer.key, tree / "image.iso", tree / SIGNATURE)):
        msg = f"the cached ISO {tree} has no valid signature by {signer.key}, so it must be made again"
        raise RuntimeError(msg)


def _copy_iso(
    project: Project, tree: Path, output: Path | None, name: str, signer: Signer | None, public_key: str | None = None
) -> Path:
    """Give the cached ISO in `tree` as `output`, or `name` in .xcraft/iso/, and return it: a read-only hard link on the
    same file system, not to change the cache through it. Its signature by `signer` is checked.
    """
    image = _verified_image(tree)
    if signer:
        _check_signature(tree, signer, public_key)
    output = (output or project.state / "iso" / name).absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    signature = output.with_name(f"{output.name}.asc")
    signature.unlink(missing_ok=True)
    if (tree / SIGNATURE).exists():
        shutil.copy2(tree / SIGNATURE, signature)
    if output.exists() and (output.samefile(tree / "image.iso") or sha256_of(output) == image.sha256):
        return output
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".iso-") as tmp:
        part = Path(tmp) / "image.iso"
        try:
            (tree / "image.iso").chmod(0o444)
            os.link(tree / "image.iso", part)
        except OSError:  # another file system
            shutil.copy2(tree / "image.iso", part)
        part.replace(output)
    return output


def _existing_iso(
    project: Project,
    key: str,
    output: Path | None,
    name: str,
    *,
    signer: Signer | None,
    public_key: str | None = None,
    fetch: bool = True,
) -> Path | None:
    """Return the ISO of `key`, copied to `output` or as `name`, when cached or, with `fetch`, in the remote storage,
    which has none of development builds, nor partial ones.
    """
    tree = cached_iso(project, key)
    if _cached(tree):
        os.utime(tree)  # used, see xcraft clean --keep-days
        return _copy_iso(project, tree, output, name, signer, public_key)
    if not project.config.remote or not fetch:
        return None
    try:
        with activity("looking for the ISO in the remote storage") as on_line:
            if trees.fetch_tree(project, iso_path(project, key), tree, on_line):
                return _copy_iso(project, tree, output, name, signer, public_key)
    except remote.RemoteError as e:
        warn(f"the remote storage is unavailable, so the ISO is made locally: {escape(str(e))}")
    return None


def _snapshot_iso_keys(project: Project, *, signer: Signer | None, dev: str | None) -> list[str]:
    """Return the keys of the full and netinstall ISOs of a snapshot of the checkout, as xcraft iso makes them: of dev
    mode with `dev`, keeping the signatures of our builds.
    """
    full = IsoRequest(signer=signer, dev=dev)
    effective = full.effective_dev(project)
    return [full.key(project, effective), replace(full, netinstall=True).key(project, effective)]


def fetch_isos(project: Project, *, signer: Signer | None, dev: str | None = None) -> bool:
    """Put the full and netinstall ISOs of a snapshot of the checkout in the cache, fetched from the remote storage when
    missing, and return whether they are all there: made by xcraft iso on a host of their architecture.
    """
    keys = _snapshot_iso_keys(project, signer=signer, dev=dev)
    if all(_cached(cached_iso(project, key)) for key in keys):
        return True
    if dev is not None or not project.config.remote:
        return False
    try:
        with activity("looking for the ISOs in the remote storage"):
            return all(
                _cached(tree := cached_iso(project, key)) or trees.fetch_tree(project, iso_path(project, key), tree)
                for key in keys
            )
    except remote.RemoteError:
        return False


def _final_isos(project: Project, *, signer: Signer | None) -> dict[str, list[tuple[str, str]]]:
    """Return the keys and file names of the ISOs of a snapshot of the checkout in final mode, by architecture."""
    platforms = {p.arch: p for p in [*project.all_platforms(), project]}
    keys = {arch: _snapshot_iso_keys(p, signer=signer, dev=None) for arch, p in platforms.items()}
    ident = _id_of([key for p in project.all_platforms() for key in keys[p.arch]])
    return {
        arch: [
            (key, iso_name(platforms[arch], netinstall=n, signer=signer, ident=ident))
            for n, key in zip((False, True), keys[arch], strict=True)
        ]
        for arch in platforms
    }


def push_isos(
    project: Project, storage: Remote, *, signer: Signer | None, isos: list[tuple[str, str]] | None = None
) -> dict[str, publish.StoredFile]:
    """Upload the cached ISOs of `isos` the storage misses, those of the checkout by default, and return their paths
    there with their SHA-256, by file name. Raise when one has not its valid signature by `signer`.
    """
    count = present = 0
    stored: dict[str, publish.StoredFile] = {}
    for key, name in isos or _final_isos(project, signer=signer)[project.arch]:
        tree, path = cached_iso(project, key), iso_path(project, key)
        if not _cached(tree):
            continue
        _verified_image(tree)
        trusted = signer or key_signer(project)
        if trees.tree_complete(storage, path, trusted=trusted):
            present += 1
        else:
            if signer:
                _check_signature(tree, signer)
            files = ["image.iso", "image.json", *([SIGNATURE] if signer else []), REPOSITORY]
            with activity("uploading the ISO", log=True):
                trees.upload_tree(storage, path, tree, files, signer=trusted)
            pages.update_pages(project, storage, [f"{path}/"])
            count += 1
        # as the manifest found or written has it, which may be of another machine's image
        stored |= _stored(storage, path, name, project.arch, trusted=trusted)
    console.print(f"{count} ISOs pushed, {present} already in the remote storage")
    return stored


def _stored(
    storage: Remote, path: str, name: str, arch: str, *, trusted: Signer | None
) -> dict[str, publish.StoredFile]:
    """Return the ISO of `arch` of the tree `path` and its signature as the manifest has them, which may be of another
    machine's image, by their file names in a snapshot; and the files of its network repository, by their paths there,
    see _copy_repository_files().
    """
    root, files = trees.read_tree(storage, path, trusted=trusted)
    stored = {name: publish.StoredFile(f"{root}/image.iso", files["image.iso"])}
    if SIGNATURE in files:
        stored[f"{name}.asc"] = publish.StoredFile(f"{root}/{SIGNATURE}", files[SIGNATURE])
    for file, digest in files.items():
        if file.startswith(f"{REPOSITORY}/"):
            stored[f"{publish.REPO}/{arch}/{file.removeprefix(f'{REPOSITORY}/')}"] = publish.StoredFile(
                f"{root}/{file}", digest
            )
    return stored


def pushed_isos(
    project: Project, storage: Remote, *, signer: Signer | None, isos: list[tuple[str, str]] | None = None
) -> dict[str, publish.StoredFile]:
    """Return the ISOs of `isos`, those of a snapshot of the checkout by default, with their signatures, if `storage`
    has them all, for a publication to copy them there, by file name; none otherwise.
    """
    trusted = signer or key_signer(project)
    paths = {name: iso_path(project, key) for key, name in isos or _final_isos(project, signer=signer)[project.arch]}
    try:
        with activity("looking for the ISOs in the remote storage"):
            if not all(trees.tree_complete(storage, path, trusted=trusted) for path in paths.values()):
                return {}
            return {
                f: stored
                for name, path in paths.items()
                for f, stored in _stored(storage, path, name, project.arch, trusted=trusted).items()
            }
    except remote.RemoteError:
        return {}


def _made_natively(arch: str) -> str:
    """Return why the ISOs of `arch` are not made on a host emulating it, and how to get them."""
    return (
        f"the ISOs of {arch} are made on {arch} hosts only. Run xcraft iso --arch {arch} there, with and without "
        f"--netinstall, then xcraft push isos, or copy its .xcraft/cache/isos/{arch}/ here in dev mode."
    )


def check_emulated_isos(
    platforms: list[Project], storage: Remote | None, *, signer: Signer | None, dev: str | None
) -> None:
    """Raise unless the ISOs of the `platforms` the host emulates are cached or in the remote storage: they are made
    natively only, as the programs of their packages run to make them.
    """
    for platform in platforms:
        if (
            not platform.native
            and not (storage and dev is None and pushed_isos(platform, storage, signer=signer))
            and not fetch_isos(platform, signer=signer, dev=dev)
        ):
            raise RuntimeError(_made_natively(platform.arch))


def _check_installed_tools(project: Project, recorded: Path) -> None:
    """Raise when the tools making the ISO, `recorded`, are not those pinned in the lock."""
    lock = load_lock(project)
    pinned, image = lock.binaries.get(project.arch, {}), {*lock.image.get(project.arch, [])}
    installed = json.loads(recorded.read_text())["installed"]
    differences = changes(
        {f"{n}-{pinned[n].evr}.{pinned[n].arch}" for n in lock.iso.get(project.arch, [])},
        {f"{n}-{p['evr']}.{p['arch']}" for n, p in installed.items() if n not in image},
    )
    if differences:
        msg = f"the tools making the ISO are not those pinned in the lock: {', '.join(differences)}"
        raise RuntimeError(msg)


def check_iso_config(project: Project) -> None:
    """Raise when the ISO of the platform cannot be made: on x86_64 and aarch64 only, for its boot loaders, with the
    installer's packages and an executable iso/hook.
    """
    if not project.config.iso.installer:
        msg = "the ISO needs the installer's packages: see [iso] in xcraft.toml"
        raise RuntimeError(msg)
    if project.arch not in resolution.ISO_ARCHES:
        msg = f"the ISOs are for {', '.join(resolution.ISO_ARCHES)}, for their boot loaders, not {project.arch}"
        raise RuntimeError(msg)
    if not os.access(project.root / "iso/hook", os.X_OK):
        msg = "the ISO needs the hook of the project, an executable iso/hook: see xcraft/buildenv/scripts/iso.py"
        raise RuntimeError(msg)


def _assemble_iso(project: Project, snapshot: Path, request: IsoRequest, repository: Path) -> Path:
    """Return the ISO assembled in .xcraft/tmp/, with the files its network repository needs in `repository`. In final
    mode the signer's key signs all packages. In development mode the ISO also trusts the original package signers.
    """
    iso, signer = project.config.iso, request.signer
    check_iso_config(project)
    # aarch64's by the tools of the host, natively but for the scriptlets of the installer's packages, see
    # buildenv/scripts/iso.py; x86's by their own, which have the boot loaders of the BIOS
    maker = project if project.arch.startswith("x86_64") else project.on_host()
    if error := resolution.resolve(project).tools_error:
        msg = f"the tools making the ISO cannot be installed: {error}"
        raise RuntimeError(msg)
    with project.tmp_dir("iso") as work:
        if signer:
            (work / "key.asc").write_text(signer.public_key())
        # of the signers of our packages, keeping the signatures of their builds in dev mode: see publish.snapshot()
        signers = sorted(snapshot.parents[1].glob(signer_key_file("*")))
        for i, key in enumerate(signers):
            shutil.copy(key, work / f"signer-{i}.asc")
        (work / "config.json").write_text(
            json.dumps({
                "snapshot": "/snapshot", "templates": "/templates", "tree": "/work/tree", "installer": iso.installer,
                "packages": iso.packages, "netinstall": request.netinstall, "signed": bool(signer),
                "keys": [
                    "/work/key.asc", *(f"/work/signer-{i}.asc" for i in range(len(signers))),
                    *(key_paths(project, work) if request.keep else []),
                ] if signer else [],
                "name": iso.name, "version": iso.version, "roots": "/roots", "arch": project.arch,
                "forcearch": project.arch if maker.arch != project.arch else None,
            })
        )  # fmt: skip
        roots = project.state / "cache/installroots" / project.arch
        roots.mkdir(parents=True, exist_ok=True)
        volumes = [f"{snapshot}:/snapshot:ro", f"{project.root / 'iso'}:/templates:ro", f"{work}:/work"]
        container.run(
            maker,
            "iso",
            f"{install_tools(maker.arch)} && {container.DNF_LOCK} python3 /xcraft/record.py /work/tools.json"
            " && sudo python3 /xcraft/iso.py /work/config.json",
            volumes=[*volumes, f"{roots}:/roots"],
            show="making the tree of the ISO",
            install=True,
        )
        _check_installed_tools(maker, work / "tools.json")
        tree = work / "tree"
        if signer and not request.netinstall:
            signer.sign_file(tree / "repodata/repomd.xml")
        _copy_repository_files(tree, repository)
        xorriso = f"xorriso -as mkisofs -quiet -o /work/image.iso -V {shlex.quote(request.volid or iso.default_volid)}"
        xorriso += " -R -J -joliet-long" + (
            # hybrid, for BIOS and UEFI, from a CD or a USB stick
            " -b boot/isolinux/isolinux.bin -c boot/isolinux/boot.cat -no-emul-boot -boot-load-size 4 -boot-info-table"
            " -isohybrid-mbr /usr/share/syslinux/isohdpfx.bin"
            " -eltorito-alt-boot -e boot/efiboot.img -no-emul-boot -isohybrid-gpt-basdat /work/tree"
            if project.arch.startswith("x86_64")
            # UEFI only, from a CD, or a USB stick by the EFI system partition appended, like Debian's
            else " -e boot/efiboot.img -no-emul-boot -append_partition 2 0xef /work/tree/boot/efiboot.img /work/tree"
        )
        container.run(
            maker, "iso", f"{install_tools(maker.arch)} && {xorriso}", volumes=volumes, show="making the ISO",
            install=True,
        )  # fmt: skip
        made = project.state / "tmp" / f"{work.name}.iso"
        shutil.move(work / "image.iso", made)
    return made


def _snapshot_iso(
    project: Project,
    snapshot: Path,
    checkout: publish.CheckoutState,
    request: IsoRequest,
    effective: str | None,
    output: Path | None = None,
    partial: dict[str, str] | None = None,
) -> tuple[Path, str]:
    """Return the ISO of `snapshot`, made of `checkout`, with its key: cached, fetched, or assembled and cached. Raise
    when the checkout or the key changed while assembling it, like the lock by a git checkout: the ISO would be of the
    one before.
    """
    with project.exclusive():
        publish.check_checkout(project, checkout)
        signer = request.signer
        key = request.key(project, effective, partial)
        name = iso_name(
            project, netinstall=request.netinstall, signer=signer, dev=effective, partial=partial is not None
        )
        if found := _existing_iso(project, key, output, name, signer=signer, fetch=not effective and partial is None):
            return found, key
        if not project.native:  # its ISOs gone since check_emulated_isos(), or their key changed, by a template
            raise RuntimeError(_made_natively(project.arch))
        tree = cached_iso(project, key)
        with project.tmp_dir("cache-iso") as work:
            staged = work / "tree"
            staged.mkdir()
            made = _assemble_iso(project, snapshot, request, staged / REPOSITORY)
            if key != request.key(project, effective, partial):
                made.unlink()
                msg = "the inputs of the ISO changed while its image was made: run again"
                raise RuntimeError(msg)
            shutil.move(made, staged / "image.iso")
            (staged / "image.json").write_text(Image(sha256=sha256_of(staged / "image.iso")).model_dump_json())
            if signer:  # once, like the builds, as a signature has a date: the same one in all the publications
                signer.sign_file(staged / "image.iso")
            tree.parent.mkdir(parents=True, exist_ok=True)
            if not _cached(tree):
                staged.rename(tree)
        return _copy_iso(project, tree, output, name, signer), key


def snapshot_isos(
    project: Project,
    snapshot: Path,
    checkout: publish.CheckoutState,
    dest: Path,
    *,
    signer: Signer | None,
    dev: str | None = None,
) -> dict[Path, str]:
    """Make the full and netinstall ISOs of `snapshot` in `dest`, the directory of the ISOs of all the architectures,
    with their detached signatures by `signer`, and return them with their keys.
    """
    dest.mkdir(parents=True, exist_ok=True)
    isos = {}
    for netinstall in (False, True):
        request = IsoRequest(netinstall=netinstall, signer=signer, dev=dev)
        iso, key = _snapshot_iso(project, snapshot, checkout, request, request.effective_dev(project))
        isos[Path(shutil.move(iso, dest / iso.name))] = key
        if (signature := iso.with_name(f"{iso.name}.asc")).exists():
            shutil.move(signature, dest / signature.name)
    return isos


def pushed_snapshot_isos(
    platforms: list[Project],
    snapshot: Path,
    checkout: publish.CheckoutState,
    storage: Remote | None,
    stored: dict[str, publish.StoredFile],
    *,
    signer: Signer | None,
    dev: str | None,
    fetch_only: bool,
) -> tuple[dict[str, publish.StoredFile], dict[str, publish.StoredFile], dict[str, str]]:
    """Return the ISOs of the `platforms` in `storage`, by file name, for a publication to copy them there: pushed
    already, or made and pushed; none of dev mode, made only. The packages `stored` are downloaded to make them, unless
    cached. With the files of the full ISOs that their network repositories need, in `storage` too, by their paths in
    the snapshot, which those made have already, see _copy_repository_files(); and the keys of all the ISOs, by
    architecture and variant: of those selected or made, rather than of the checkout, which may have changed since.
    Raise with `fetch_only` when the storage does not have them all.
    """
    # by key with their file names, as selected or made: the checkout may change meanwhile
    final = _final_isos(platforms[0], signer=signer) if storage and dev is None and platforms else {}
    selected = {p.arch: final[p.arch] for p in platforms if p.arch in final}
    pushed = {
        p.arch: pushed_isos(p, storage, signer=signer, isos=selected[p.arch])
        for p in platforms
        if storage and dev is None
    }
    for platform in platforms:
        if pushed.get(platform.arch):
            console.print(
                f"[bold green]✓[/] the ISOs of {platform.arch}, pushed: {', '.join(sorted(pushed[platform.arch]))}"
            )
            continue
        if fetch_only:
            msg = f"the ISOs of {platform.arch} are not in the remote storage: run xcraft push isos"
            raise BuildError(msg)
        console.print(f"getting the ISOs for {platform.arch}")
        # made from its packages, unless made already
        if storage and stored and not fetch_isos(platform, signer=signer, dev=dev):
            publish.materialize(storage, snapshot, stored, f"{publish.REPO}/{platform.arch}")
        repo = snapshot / publish.REPO / platform.arch
        made = snapshot_isos(platform, repo, checkout, snapshot / publish.ISO_DIR, signer=signer, dev=dev)
        selected[platform.arch] = [(key, iso.name) for iso, key in made.items()]
        if (files := cached_iso(platform, selected[platform.arch][0][0]) / REPOSITORY).is_dir():  # of the full ISO
            shutil.copytree(files, repo, dirs_exist_ok=True)
        for iso in made:
            console.print(f"[bold green]✓[/] {iso}")
    inputs = {
        f"{arch}/{'netinstall' if netinstall else 'full'}": key
        for arch, isos in selected.items()
        for netinstall, (key, _) in zip((False, True), isos, strict=True)
    }
    if not (storage and dev is None and platforms):  # those of the checkout only: of final builds
        return {}, {}, inputs
    stored = {
        file: source
        for platform in platforms
        for file, source in (
            pushed.get(platform.arch) or push_isos(platform, storage, signer=signer, isos=selected[platform.arch])
        ).items()
    }
    repository = {f: s for f, s in stored.items() if f.startswith(f"{publish.REPO}/")}
    return {f: s for f, s in stored.items() if f not in repository}, repository, inputs


def _public_key(project: Project, fingerprint: str) -> str | None:
    """Return the public key `fingerprint` that a remote storage trusts, from the keyring of [sign], or gpg's, or one of
    them, or None.
    """
    storages = project.config.remote.values()
    if not any(fingerprint in storage.trusted_keys for storage in storages):
        return None
    with contextlib.suppress(SigningError):  # offline too, like with the storage unreachable
        if local := key_signer(project, fingerprint):
            return local.public_key()
    for storage in storages:
        with contextlib.suppress(remote.RemoteError):
            if public_key := trees.public_key(storage, fingerprint):
                return public_key
    return None


def _build_signers(project: Project) -> list[Signer]:
    return [
        Signer(key) for key in sorted({k for storage in project.config.remote.values() for k in storage.trusted_keys})
    ]


def checkout_iso_keys(project: Project, dev: str) -> set[str]:
    """Return the keys of the ISOs of the checkout that xcraft clean keeps: full and netinstall, signed with the default
    key, the keys of the builds of the storage, or unsigned, of final or development builds, of dev mode or not; not
    those of another volume id or without the tests, made again if needed.
    """
    signers = [key_signer(project), *_build_signers(project), None]
    idents = [None, dev] if dev_suffixes(project, dev) else [None]
    return {
        iso_key(project, netinstall=netinstall, volid=None, signer=signer, dev=ident, keep=keep)
        for netinstall in (False, True)
        for signer in signers
        for ident in idents
        for keep in (False, True)
    }


def _checkout_key(project: Project, request: IsoRequest, effective: str | None) -> str:
    partial = None if request.only is None else publish.partial_keys(project, request.only, effective)[0]
    return request.key(project, effective, partial)


def _published_signers(project: Project, request: IsoRequest, effective: str | None) -> list[Signer]:
    """Return the keys of the ISOs CI published that checkout_iso() takes for `request`: none of development builds,
    nor partial ones.
    """
    if effective or not request.published or request.only is not None:
        return []
    return [ci for ci in _build_signers(project) if ci.key != (request.signer and request.signer.key)]


def builder_iso_keys(project: Project, request: IsoRequest) -> list[str]:
    """Return the keys a builder may have produced or fetched from CI, in preference order."""
    effective = request.effective_dev(project)
    key = _checkout_key(project, request, effective)
    published = [
        iso_key(project, netinstall=request.netinstall, volid=request.volid, signer=ci)
        for ci in _published_signers(project, request, effective)
    ]
    return [key, *published]


def existing_checkout_iso(project: Project, request: IsoRequest, output: Path | None = None) -> Path | None:
    """Return the ISO checkout_iso() gives for `request` when there is one to take rather than make: cached, in the
    remote storage, or published by CI with `published`.
    """
    with project.exclusive():
        # of a partial one, by the keys of the builds it would have, like once made on a builder
        effective, partial = request.effective_dev(project), request.only is not None
        key = _checkout_key(project, request, effective)
        name = iso_name(project, netinstall=request.netinstall, signer=request.signer, dev=effective, partial=partial)
        if found := _existing_iso(
            project, key, output, name, signer=request.signer, fetch=not effective and not partial
        ):
            return found
        for ci in _published_signers(project, request, effective):
            ci_key = iso_key(project, netinstall=request.netinstall, volid=request.volid, signer=ci)
            ci_name = iso_name(project, netinstall=request.netinstall, signer=ci)
            if (public_key := _public_key(project, ci.key)) and (
                found := _existing_iso(project, ci_key, output, ci_name, signer=ci, public_key=public_key)
            ):
                return found
    return None


def _checkout_snapshot(
    project: Project, request: IsoRequest, effective: str | None
) -> tuple[Path, publish.CheckoutState, dict[str, str] | None]:
    """Return the repository of the architecture of a local snapshot of the checkout for the ISOs of `request`, without
    the source packages, what it was made of, and the keys of the packages of a partial one.
    """
    check_iso_config(project)  # before the snapshot
    resolution.prepare(project)
    dest = (project.state / "publish").absolute()
    built, _, checkout = publish.snapshot(
        [project],
        dest,
        signer=request.signer,
        storage=None,
        build=False,
        dev=effective,
        nocheck=request.skip_tests(effective),
        keep=request.keep,
        only=request.only,
        sources=False,
    )
    return dest / publish.REPO / project.arch, checkout, None if request.only is None else built[0][1]


def checkout_iso(project: Project, request: IsoRequest, output: Path | None = None) -> Path:
    """Return the ISO of the checkout: build or fetch its packages, assemble a local snapshot, and make its ISO.

    With the development builds `dev`, or final builds only without, and without the tests of the specs with `nocheck`.
    With `dev`, in dev mode, our packages keep the signatures of their builds. With `published`, the ISO CI published is
    taken rather than made when the one of `signer` is neither cached nor stored. With `only`, a partial ISO: only these
    packages are built, the others are their latest builds, with a key and a name of its own.
    """
    with project.exclusive():
        if found := existing_checkout_iso(project, request, output):
            return found
        effective = request.effective_dev(project)
        repo, checkout, partial = _checkout_snapshot(project, request, effective)
        return _snapshot_iso(project, repo, checkout, request, effective, output, partial)[0]


def checkout_netinstall(project: Project, request: IsoRequest) -> tuple[Path, Path]:
    """Return the netinstall ISO of the checkout, see checkout_iso(), and its network repository: the repository of the
    local snapshot it is made of, with the files of the root of the full ISO that the installer reads there, see
    _copy_repository_files(). The full ISO is made too, unless cached.
    """
    with project.exclusive():
        effective = request.effective_dev(project)
        repo, checkout, partial = _checkout_snapshot(project, request, effective)
        full = replace(request, netinstall=False)
        _, key = _snapshot_iso(project, repo, checkout, full, effective, partial=partial)
        if not (files := cached_iso(project, key) / REPOSITORY).is_dir():
            msg = (
                f"the full ISO {cached_iso(project, key)} has none of the files the installer reads in a network "
                "repository, as it was made before xcraft kept them: remove it, to make it again"
            )
            raise RuntimeError(msg)
        shutil.copytree(files, repo, dirs_exist_ok=True)
        netinstall = replace(request, netinstall=True)
        return _snapshot_iso(project, repo, checkout, netinstall, effective, partial=partial)[0], repo
