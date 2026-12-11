"""The installation ISO, made from a snapshot of the distribution, with the hook of the project, iso/hook.

Its repository is the closure of [iso] packages in the snapshot, and install.img, the installer's root filesystem, is
installed from the snapshot too, which has its packages. The tools making it, which are not in the build
environment image, are installed in its containers, from the packages pinned for them in the lock.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shlex
import shutil
import tempfile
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
    """Return the command installing the tools making the ISO of `arch`, which the image does not have, from the
    pinned packages only.
    """
    return (
        f"{container.DNF_LOCK} dnf -q -y --disablerepo='*' --enablerepo={REPO_ID} --setopt=install_weak_deps=False "
        "install " + " ".join(resolution.iso_tools(arch))
    )


SIGNATURE = "image.iso.asc"
"""The detached signature of a cached ISO, by the key of its snapshot, made with it."""


class Image(BaseModel):
    """A cached ISO: its SHA-256."""

    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _templates_hash(project: Project) -> str:
    """Return the hash of the templates of the ISO: their files, with whether they are executable, which gives their
    modes in the ISO, see copy_templates() in buildenv/scripts/iso.py, and the targets of their links, like the units
    masked by links to /dev/null.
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
    """Return the release suffixes of the development builds `dev` of the ISO of the checkout.

    None for final builds, nor for packages whose build ID is the main branch's. Read without preparing the lock when
    they are all final ones, see final_only().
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
    """Return the key of the ISO of the checkout, with the development builds `dev`, if any, and with the builds
    without the tests of their specs with `nocheck`, and keeping the signatures of our builds with `keep`: what it is
    made of. Of a partial one with the keys of the builds of our packages it has, `partial`, if given, see
    publish.partial_keys().

    Read without the secret key of `signer`, and without containers but for the development builds, whose suffixes
    need the lock prepared, see dev_suffixes().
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
    """Return the keys of the full and netinstall ISOs of a snapshot of the checkout, by architecture and variant: of
    dev mode with the development builds `dev`, see _snapshot_iso_keys().
    """
    full, netinstall = _snapshot_iso_keys(project, signer=signer, dev=dev)
    return {f"{project.arch}/full": full, f"{project.arch}/netinstall": netinstall}


def _id_of(keys: list[str]) -> str:
    """Return the identifier of the ISOs of `keys`, of all the architectures: the beginning of a hash of them."""
    return hashlib.sha256(json.dumps(sorted(keys)).encode()).hexdigest()[:6]


def iso_id(project: Project, *, signer: Signer | None) -> str:
    """Return the identifier of the ISOs of the checkout, the same for all the architectures and variants: the
    beginning of a hash of all their keys.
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
    """Return the file name of an ISO of the checkout: the name and version of the distribution, with its
    identifier, `ident` or the one of the checkout, the one of its development builds `dev`, if any, and its
    architecture, of a `partial` one too.
    """
    iso, ident = project.config.iso, f"{ident or iso_id(project, signer=signer)}{f'.{dev}' if dev else ''}"
    variant = f"{'-netinstall' if netinstall else ''}{'-partial' if partial else ''}"
    return f"{iso.name}-{iso.version}-{ident}-{project.arch}{variant}.iso"


def cached_iso(project: Project, key: str) -> Path:
    """Return the directory of a cached ISO."""
    return project.state / "cache/isos" / project.arch / key


ISOS = f"{INTERNAL}/isos"
"""The ISOs pushed in the remote storage, a tree by architecture and key, see iso_path()."""


def iso_path(project: Project, key: str) -> str:
    """Return the path of the tree of the ISO of `key` in the remote storage."""
    return f"{ISOS}/{project.arch}/{key}"


def _cached(tree: Path) -> bool:
    """Return whether the cached ISO `tree` is there, with its metadata: one without, which lost them, is removed, for
    the ISO to be fetched or made again.
    """
    if (tree / "image.iso").is_file() and (tree / "image.json").is_file():
        return True
    shutil.rmtree(tree, ignore_errors=True)
    return False


def _verified_image(tree: Path) -> Image:
    """Return the metadata of the cached ISO in `tree`. Raise when the ISO does not match its SHA-256."""
    image = Image.model_validate_json((tree / "image.json").read_text())
    if sha256_of(tree / "image.iso") != image.sha256:
        msg = f"cached ISO does not match its SHA-256: {tree}"
        raise RuntimeError(msg)
    return image


def _check_signature(tree: Path, signer: Signer, public_key: str | None = None) -> None:
    """Raise when the cached ISO `tree` has not its valid detached signature by `signer`, of `public_key`, or else of
    its keyring.
    """
    public_key = public_key or signer.public_key()
    if not ((tree / SIGNATURE).exists() and signed_by(public_key, signer.key, tree / "image.iso", tree / SIGNATURE)):
        msg = f"the cached ISO {tree} has no valid signature by {signer.key}, so it must be made again"
        raise RuntimeError(msg)


def _copy_iso(
    project: Project, tree: Path, output: Path | None, name: str, signer: Signer | None, public_key: str | None = None
) -> Path:
    """Give the cached ISO in `tree` as `output`, or as `name` in .xcraft/iso/ by default, and return it: a hard link
    to it, not a copy, on the same file system, like in .xcraft/: read-only, not to change the cache through it.
    Raise when it is signed by `signer`, of `public_key`, without its valid detached signature, see _check_signature().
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
    """Return the ISO of `key`, signed by `signer`, if any, of `public_key`, or else of its keyring, copied to `output`
    or as `name`, when cached or, with `fetch`, in the remote storage, which has none of development builds, nor
    partial ones.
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
    """Return the keys of the full and netinstall ISOs of a snapshot of the checkout signed by `signer`, see
    snapshot_isos(), the same as xcraft iso makes: of dev mode with the development builds `dev`, keeping the
    signatures of our builds.
    """
    dev, _, keep = _modes(project, dev, nocheck=False)
    return [iso_key(project, netinstall=n, volid=None, signer=signer, dev=dev, keep=keep) for n in (False, True)]


def fetch_isos(project: Project, *, signer: Signer | None, dev: str | None = None) -> bool:
    """Put the full and netinstall ISOs of a snapshot of the checkout in the cache, see _snapshot_iso_keys(), fetched
    from the remote storage when missing, which has none of dev mode, and return whether they are all there: made
    by xcraft iso, like on a host of their architecture, which pushes them, or hands its cache over, in dev mode.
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
    """Return the keys and the file names of the full and netinstall ISOs of a snapshot of the checkout in final mode,
    by architecture, see _snapshot_iso_keys(): the names from the same keys, read once.
    """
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
    """Upload the cached ISOs of the checkout the storage misses, and return their paths there, with their SHA-256,
    by file name: the full and netinstall ones of `isos`, by key with their file names, those of the checkout by
    default. Raise when one signed by `signer` has not its valid detached signature.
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
            files = ["image.iso", "image.json", *([SIGNATURE] if signer else [])]
            with activity("uploading the ISO", log=True):
                trees.upload_tree(storage, path, tree, files, signer=trusted)
            pages.update_pages(project, storage, [f"{path}/"])
            count += 1
        # as the manifest found or written has it, which may be of another machine's image
        stored |= _stored(storage, path, name, trusted=trusted)
    console.print(f"{count} ISOs pushed, {present} already in the remote storage")
    return stored


def _stored(storage: Remote, path: str, name: str, *, trusted: Signer | None) -> dict[str, publish.StoredFile]:
    """Return the ISO of the tree `path` of `storage` and its signature, if any, as the manifest found has them, which
    may be of another machine's image, by their file names in a snapshot, the ISO's `name`.
    """
    root, files = trees.read_tree(storage, path, trusted=trusted)
    stored = {name: publish.StoredFile(f"{root}/image.iso", files["image.iso"])}
    if SIGNATURE in files:
        stored[f"{name}.asc"] = publish.StoredFile(f"{root}/{SIGNATURE}", files[SIGNATURE])
    return stored


def pushed_isos(
    project: Project, storage: Remote, *, signer: Signer | None, isos: list[tuple[str, str]] | None = None
) -> dict[str, publish.StoredFile]:
    """Return the full and netinstall ISOs of `isos`, by key with their file names, by default of a snapshot of the
    checkout in final mode, see _final_isos(), with their signatures, if `storage` has them all, pushed by xcraft push
    isos, for a publication to copy them there rather than download them, by file name; none otherwise.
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
                for f, stored in _stored(storage, path, name, trusted=trusted).items()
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
    """Raise unless the ISOs of the `platforms` the host emulates are in `storage`, if any, cached, or in the remote
    storage: they are made natively only, as the programs of their packages run to make them, like their builds.
    """
    for platform in platforms:
        if (
            not platform.native
            and not (storage and dev is None and pushed_isos(platform, storage, signer=signer))
            and not fetch_isos(platform, signer=signer, dev=dev)
        ):
            raise RuntimeError(_made_natively(platform.arch))


def _check_installed_tools(project: Project, recorded: Path) -> None:
    """Raise when the tools making the ISO, `recorded` by record.py, are not those pinned in the lock, besides the
    image's.
    """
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
    installer's packages, and the hook of the project, an executable iso/hook.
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


def _assemble_iso(
    project: Project, snapshot: Path, *, netinstall: bool, volid: str | None, signer: Signer | None, keep: bool
) -> Path:
    """Make the ISO of `snapshot`, its binaries for the architecture, in .xcraft/tmp/, and return it: trusting the key
    of `signer`, if any, which signs all its packages in final mode, or else, with `keep`, those of the signers of
    our packages and of the upstream repositories too.
    """
    iso = project.config.iso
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
                "packages": iso.packages, "netinstall": netinstall, "signed": bool(signer),
                "keys": [
                    "/work/key.asc", *(f"/work/signer-{i}.asc" for i in range(len(signers))),
                    *(key_paths(project, work) if keep else []),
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
        if signer and not netinstall:
            signer.sign_file(tree / "repodata/repomd.xml")
        xorriso = f"xorriso -as mkisofs -quiet -o /work/image.iso -V {shlex.quote(volid or iso.default_volid)}"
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
    output: Path | None,
    *,
    netinstall: bool,
    volid: str | None,
    signer: Signer | None,
    dev: str | None = None,
    nocheck: bool = False,
    keep: bool = False,
    partial: dict[str, str] | None = None,
) -> tuple[Path, str]:
    """Return the ISO of `snapshot`, made of `checkout`, with the development builds `dev`, if any, and those without
    the tests of their specs with `nocheck`, keeping the signatures of our builds with `keep`, with its key: cached,
    fetched, or assembled and cached by the key of the checkout, or of a partial one, with the keys of its builds,
    `partial`.

    Raise when the checkout is not the snapshot's anymore, or when the key changed while assembling it, like the lock
    by a git checkout: the ISO would be of the one before.
    """
    with project.exclusive():
        publish.check_checkout(project, checkout)
        modes = {"netinstall": netinstall, "volid": volid, "signer": signer, "dev": dev, "nocheck": nocheck}
        key = iso_key(project, **modes, keep=keep, partial=partial)
        name = iso_name(project, netinstall=netinstall, signer=signer, dev=dev, partial=partial is not None)
        if found := _existing_iso(project, key, output, name, signer=signer, fetch=not dev and partial is None):
            return found, key
        if not project.native:  # its ISOs gone since check_emulated_isos(), or their key changed, by a template
            raise RuntimeError(_made_natively(project.arch))
        made = _assemble_iso(project, snapshot, netinstall=netinstall, volid=volid, signer=signer, keep=keep)
        if key != iso_key(project, **modes, keep=keep, partial=partial):
            made.unlink()
            msg = "the inputs of the ISO changed while its image was made: run again"
            raise RuntimeError(msg)
        tree = cached_iso(project, key)
        with project.tmp_dir("cache-iso") as work:
            staged = work / "tree"
            staged.mkdir()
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
    """Make the full and netinstall ISOs of `snapshot`, its binaries for the architecture, made of `checkout`, in
    `dest`, with their detached signatures by `signer`, if any, made with them, and return them, with their keys: of
    dev mode with the development builds `dev`, keeping the signatures of our builds.

    `dest` is the directory of the ISOs of all the architectures.
    """
    dest.mkdir(parents=True, exist_ok=True)
    isos = {}
    for netinstall in (False, True):
        iso, key = _snapshot_iso(
            project,
            snapshot,
            checkout,
            None,
            netinstall=netinstall,
            volid=None,
            signer=signer,
            dev=dev if dev_suffixes(project, dev) else None,
            keep=dev is not None,
        )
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
) -> tuple[dict[str, publish.StoredFile], dict[str, str]]:
    """Return the full and netinstall ISOs of the `platforms` in `storage`, if any, by file name, for a publication of
    the snapshot `snapshot`, made of `checkout`, to copy them there: those pushed already, see pushed_isos(), or made
    in its ISO directory, see snapshot_isos(), and pushed; none of dev mode with the development builds `dev`, made
    only. The packages the storage has, `stored`, as publish.snapshot() returns them, are downloaded to make them,
    unless they are cached, see fetch_isos(). With the keys of all the ISOs, by architecture and variant, as
    iso_inputs(): of those selected or made, rather than of the checkout, which may have changed since.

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
        for iso in made:
            console.print(f"[bold green]✓[/] {iso}")
    inputs = {
        f"{arch}/{'netinstall' if netinstall else 'full'}": key
        for arch, isos in selected.items()
        for netinstall, (key, _) in zip((False, True), isos, strict=True)
    }
    if not (storage and dev is None and platforms):  # those of the checkout only: of final builds
        return {}, inputs
    stored = {
        file: source
        for platform in platforms
        for file, source in (
            pushed.get(platform.arch) or push_isos(platform, storage, signer=signer, isos=selected[platform.arch])
        ).items()
    }
    return stored, inputs


def _public_key(project: Project, fingerprint: str) -> str | None:
    """Return the public key `fingerprint`, which a remote storage trusts, for all the buckets, from the keyring of
    [sign], or gpg's, or else from one of them, or None when untrusted, or none gives it.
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
    """Return the keys of the builds of the remote storages, which sign what CI publishes, see Remote.trusted_keys."""
    return [
        Signer(key) for key in sorted({k for storage in project.config.remote.values() for k in storage.trusted_keys})
    ]


def checkout_iso_keys(project: Project, dev: str) -> set[str]:
    """Return the keys of the ISOs of the checkout, which xcraft clean keeps: the full and netinstall ones, signed with
    the default key, with those of the builds of the storage, like CI's, or unsigned, of final builds, or of the
    development builds `dev`, of dev mode or not, but those of another volume id or without the tests of the specs,
    made again if needed.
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


def _modes(project: Project, dev: str | None, *, nocheck: bool) -> tuple[str | None, bool, bool]:
    """Return the development builds of the ISO of the checkout with `dev`, whether without the tests of their specs
    with `nocheck`, and whether our packages keep the signatures of their builds, see checkout_iso().
    """
    keep = dev is not None
    dev = dev if dev_suffixes(project, dev) else None  # of final builds only otherwise, like the remote storage's
    return dev, nocheck and dev is not None, keep  # without the tests: of the development builds only


def checkout_iso_key(
    project: Project,
    *,
    netinstall: bool,
    volid: str | None,
    signer: Signer | None,
    dev: str | None,
    nocheck: bool,
    only: list[str] | None = None,
) -> str:
    """Return the key of the ISO checkout_iso() gives with the same arguments, see iso_key(): once its packages are
    built, for a partial one, of `only`.
    """
    dev, nocheck, keep = _modes(project, dev, nocheck=nocheck)
    partial = None if only is None else publish.partial_keys(project, only, dev)[0]
    return iso_key(
        project, netinstall=netinstall, volid=volid, signer=signer, dev=dev, nocheck=nocheck, keep=keep, partial=partial
    )


def _published_signers(
    project: Project, signer: Signer | None, *, dev: str | None, published: bool, only: list[str] | None
) -> list[Signer]:
    """Return the keys of the ISOs CI published, which checkout_iso() takes with `published` rather than make the one
    of `signer`: none of the development builds `dev`, as returned by _modes(), nor partial ones, of `only`.
    """
    if dev or not published or only is not None:
        return []
    return [ci for ci in _build_signers(project) if ci.key != (signer and signer.key)]


def published_iso_keys(
    project: Project,
    *,
    netinstall: bool,
    volid: str | None,
    signer: Signer | None,
    dev: str | None,
    only: list[str] | None,
) -> list[str]:
    """Return the keys of the ISOs CI published that checkout_iso() takes with `published` and the same arguments,
    see _published_signers().
    """
    dev = _modes(project, dev, nocheck=False)[0]
    return [
        iso_key(project, netinstall=netinstall, volid=volid, signer=ci)
        for ci in _published_signers(project, signer, dev=dev, published=True, only=only)
    ]


def existing_checkout_iso(
    project: Project,
    output: Path | None = None,
    *,
    netinstall: bool = False,
    volid: str | None = None,
    signer: Signer | None = None,
    dev: str | None = None,
    nocheck: bool = False,
    published: bool = False,
    only: list[str] | None = None,
) -> Path | None:
    """Return the ISO checkout_iso() gives with the same arguments when there is one to take rather than make: cached,
    or in the remote storage, signed by `signer`, or else, with `published`, one CI published.
    """
    with project.exclusive():
        # of a partial one, by the keys of the builds it would have, like once made on a builder
        key = checkout_iso_key(
            project, netinstall=netinstall, volid=volid, signer=signer, dev=dev, nocheck=nocheck, only=only
        )
        dev = _modes(project, dev, nocheck=nocheck)[0]
        name = iso_name(project, netinstall=netinstall, signer=signer, dev=dev, partial=only is not None)
        if found := _existing_iso(project, key, output, name, signer=signer, fetch=not dev and only is None):
            return found
        for ci in _published_signers(project, signer, dev=dev, published=published, only=only):
            ci_key = iso_key(project, netinstall=netinstall, volid=volid, signer=ci)
            ci_name = iso_name(project, netinstall=netinstall, signer=ci)
            if (public_key := _public_key(project, ci.key)) and (
                found := _existing_iso(project, ci_key, output, ci_name, signer=ci, public_key=public_key)
            ):
                return found
    return None


def checkout_iso(
    project: Project,
    output: Path | None = None,
    *,
    netinstall: bool = False,
    volid: str | None = None,
    signer: Signer | None = None,
    dev: str | None = None,
    nocheck: bool = False,
    published: bool = False,
    only: list[str] | None = None,
) -> Path:
    """Return the ISO of the checkout: build or fetch its packages, assemble a local snapshot, and make its ISO.

    With the development builds `dev`, like xcraft build makes them, or final builds only without, and without the
    tests of the specs with `nocheck`. With `dev`, in dev mode, our packages keep the signatures of their builds, and
    the ISO imports all their keys. With `published`, when the ISO signed by `signer` is neither cached nor in the
    remote storage, the one CI published, signed with a key of the builds of the storage, is taken rather than made.

    With `only`, a partial ISO, to iterate quickly: only these packages are built, and the others are their latest
    builds, see publish.partial_keys(), with a key and a name of its own, which tell it apart from the checkout's.
    """
    with project.exclusive():
        if found := existing_checkout_iso(
            project,
            output,
            netinstall=netinstall,
            volid=volid,
            signer=signer,
            dev=dev,
            nocheck=nocheck,
            published=published,
            only=only,
        ):
            return found
        dev, nocheck, keep = _modes(project, dev, nocheck=nocheck)
        check_iso_config(project)  # before the snapshot
        resolution.prepare(project)
        dest = (project.state / "publish").absolute()
        built, _, checkout = publish.snapshot(
            [project],
            dest,
            signer=signer,
            storage=None,
            build=False,
            dev=dev,
            nocheck=nocheck,
            keep=keep,
            only=only,
            sources=False,
        )
        return _snapshot_iso(
            project,
            dest / publish.REPO / project.arch,
            checkout,
            output,
            netinstall=netinstall,
            volid=volid,
            signer=signer,
            dev=dev,
            nocheck=nocheck,
            keep=keep,
            partial=None if only is None else built[0][1],
        )[0]
