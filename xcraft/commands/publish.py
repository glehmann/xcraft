"""xcraft publish."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import typer

from xcraft import branches
from xcraft.buildenv import buildlock
from xcraft.buildenv.resolution import ISO_ARCHES
from xcraft.builds import buildid
from xcraft.builds.cache import BuildError, cache_keys, cached_build, is_dev_build
from xcraft.builds.scheduler import update_build_ids
from xcraft.commands import (
    VERSIONS,
    Locked,
    To,
    check_dev_ident,
    complete_arch,
    prepared_project,
    remote_storage,
    sign_builds,
    staged,
)
from xcraft.display import console, warn
from xcraft.distribution import publish as publisher
from xcraft.distribution.iso import check_emulated_isos, check_iso_config, pushed_snapshot_isos
from xcraft.distribution.publish import ISO_DIR, REPO, snapshot, snapshot_tree
from xcraft.distribution.upload import Uploader, check_architectures, repo_file, write_snapshot_files
from xcraft.packaging import links
from xcraft.project import Project, Remote
from xcraft.signing import SigningError, run_signer, snapshot_signer
from xcraft.storage import trees

Only = Annotated[
    Literal["repos", "isos"] | None,
    typer.Argument(help="Select repos or isos. Omit to publish both when ISOs are configured.", show_default=False),
]
Local = Annotated[bool, typer.Option("--local", help="Create a local snapshot without publishing it.")]
Output = Annotated[
    Path | None,
    typer.Option(help="Save a local copy here. Defaults to .xcraft/publish/. Add --local to skip publication."),
]
PublishDev = Annotated[
    str | None,
    typer.Option(
        "--dev",
        metavar="NAME",
        rich_help_panel=VERSIONS,
        help="Include development builds named NAME in this stage only. xcraft never pushes them as builds. It "
        "copies final builds and upstream packages from main, keeps the original signatures and includes the "
        "keys in the stage.",
        show_default=False,
    ),
]
Key = Annotated[
    str | None,
    typer.Option(
        "--key",
        metavar="FINGERPRINT",
        envvar="XCRAFT_KEY",
        help="Sign with this GPG key. The dev remote defaults to the developer key. Other remotes and local "
        "snapshots prefer \\[sign], then the developer key.",
    ),
]
DevKey = Annotated[bool, typer.Option("--dev-key", help="Sign with the developer key for testing.")]
Stage = Annotated[
    str | None,
    typer.Option(
        "--stage",
        help="Select the destination stage. Defaults to stage in \\[publish], then your username.",
    ),
]
Summary = Annotated[
    Path | None,
    typer.Option(
        help="After remote publication, write snapshot links, how a host uses the repositories and development "
        "builds to a Markdown file. --local writes no summary.",
        show_default=False,
    ),
]
FetchOnly = Annotated[
    bool,
    typer.Option(
        "--fetch-only",
        help="Fail if a package or ISO needs building. Combine with --locked and omit --dev to promote builds "
        "using the recorded build IDs without renumbering.",
    ),
]
DivergeFrom = Annotated[
    list[str] | None,
    typer.Option(
        "--diverge-from",
        metavar="COMMIT",
        help="Waive the ancestry check for this published commit after reviewing omitted fixes. COMMIT must match "
        "the recorded value exactly, including any suffix. All other checks still apply. Repeatable.",
        show_default=False,
    ),
]
Withdraw = Annotated[
    bool,
    typer.Option(
        "--withdraw",
        help="Override the stage's checks for downgrades or different builds of the same version and release. See "
        "\\[publish.stages]. Unavailable for ISOs alone or the stable stage.",
    ),
]
Arch = Annotated[
    str | None,
    typer.Option(
        help="Select one RPM architecture or all. Defaults to all for publication. Local snapshots use "
        "$XCRAFT_ARCH, then a native platform, then the first configured platform.",
        show_default=False,
        autocompletion=lambda incomplete: [a for a in [*complete_arch(incomplete), "all"] if a.startswith(incomplete)],
    ),
]


def _iso_platforms(project: Project, platforms: list[Project], only: str | None) -> list[Project]:
    """Return the `platforms` of the ISOs to publish, unless `only` the repos: those of the architectures with ISOs,
    when [iso] has the installer's packages.
    """
    if only == "isos" and not project.config.iso.installer:
        msg = "No installer packages configured for ISO publication. Check [iso] in xcraft.toml."
        raise typer.BadParameter(msg)
    if only == "repos" or not project.config.iso.installer:
        return []
    if not (found := [p for p in platforms if p.arch in ISO_ARCHES]) and only == "isos":
        msg = f"the ISOs are for {', '.join(ISO_ARCHES)}, not {', '.join(p.arch for p in platforms)}"
        raise typer.BadParameter(msg)
    for platform in found:  # before the snapshot
        check_iso_config(platform)
    return found


def _write_summary(
    path: Path, uploader: Uploader, built: list[tuple[Project, dict[str, str]]], name: str, *, isos: bool
) -> None:
    """Write in `path`, as Markdown, where the snapshot `name` is published, with its ISOs with `isos`, how a host uses
    its repositories, if any, of the platforms `built`, and the files of the development builds.
    """
    project, storage = uploader.project, uploader.storage
    url = storage.url.rstrip("/")

    def link(tree: str, file: str) -> str:
        return f"[{file}]({url}/{quote(f'{tree}/{file}')})"

    lines = []
    if built:
        lines += [f"- Repositories: {url}/{snapshot_tree(project, 'repos', name)}/"]
    if isos:
        tree = snapshot_tree(project, "isos", name)
        files = trees.read_manifest(storage, tree, trusted=uploader.signer)
        lines += [f"- ISO: {link(tree, f)}" for f in sorted(files) if f.endswith(".iso")]
    for platform, keys in built:
        tree = snapshot_tree(platform, "repos", name)
        lines += [
            "",
            f"On the {platform.arch} hosts, to install its packages:",
            "```sh",
            f"dnf config-manager --add-repo {url}/{tree}/{repo_file(platform)}",
            "dnf upgrade --refresh",
            "```",
        ]
        if dev := {n: cached_build(platform, n, k) for n, k in sorted(keys.items()) if is_dev_build(k)}:
            lines += ["", f"Development builds, {platform.arch}, by source package:", ""]
        for package, build in dev.items():
            files = [(f"{REPO}/{platform.arch}", f.name) for f in sorted(build.glob("RPMS/*/*.rpm"))]
            files += [(f"{REPO}/Source", f.name) for f in sorted(build.glob("SRPMS/*.rpm"))]
            lines += [f"- {package}", *(f"  - {link(f'{tree}/{repo}', f)}" for repo, f in files)]
    path.write_text("\n".join(lines) + "\n")


def _check_promotion(project: Project, *, promotion: bool) -> None:
    """Check a promotion, which publishes a commit as it is, its build IDs as recorded, see Project.promoted: from a
    checkout without changes; and a publication from a stage branch, stage/<release>/<stage>, which is one, of its
    release and stage.
    """
    if promotion and (commit := branches.commit(project)) and commit.endswith("-dirty"):
        msg = "A promotion must publish an unchanged commit. The checkout has local changes."
        raise typer.BadParameter(msg)
    if not (target := branches.promoted_stage()):
        return
    branch = f"stage/{target[0]}/{target[1]}"
    if not promotion:
        msg = f"{branch} requires a promotion. Use --locked --fetch-only and omit --dev."
        raise typer.BadParameter(msg)
    head = branches.git(project, "rev-parse", "-q", "--verify", "HEAD")
    if not head or branches.git(project, "status", "--porcelain") != "":
        msg = f"Promoting {branch} requires a clean Git checkout of its commit."
        raise typer.BadParameter(msg)
    if (pushed := branches.pushed_commit()) and pushed != head:
        msg = (
            f"The pushed commit for {branch} is {pushed[:12]}, but the checkout is at {head[:12]}. Promotion "
            "requires the same commit."
        )
        raise typer.BadParameter(msg)
    if target != (project.config.publish.release, project.config.publish.stage):
        msg = (
            f"{branch} targets release {target[0]}, stage {target[1]}. This publication targets release "
            f"{project.config.publish.release}, stage {project.config.publish.stage}. Check --stage and the "
            "release in [publish]."
        )
        raise typer.BadParameter(msg)


def _check_promoted_builds(platforms: list[Project], *promoted: Remote) -> None:
    """Check that the main remote storage has the builds a promotion publishes, of the build IDs as recorded, on each
    of the `platforms`: whole, and signed by one of its trusted keys, whatever the local cache has. Its builds are those
    published, signed again by the key of another storage, like the release one, or those a previous promotion signed
    there: `promoted`, trusting this key only.
    """
    if missing := publisher.unsigned_builds(platforms, buildid.read(platforms[0]), *promoted):
        msg = (
            f"the main remote storage has no build of {', '.join(missing)} signed by a key it trusts, which a "
            "promotion publishes: push them, or promote a commit whose builds it has"
        )
        raise BuildError(msg)


def _check_locked() -> None:
    """Fail, with --locked, on the dependencies the builds found that the lock of the builds does not have, before
    anything is published.
    """
    if buildlock.report_deferred():
        raise typer.Exit(1)


def publish(  # noqa: C901, PLR0912, PLR0915
    only: Only = None,
    locked: Locked = False,
    local: Local = False,
    output: Output = None,
    dev_key: DevKey = False,
    key: Key = None,
    to: To = "dev",
    stage: Stage = None,
    arch: Arch = None,
    dev: PublishDev = None,
    summary: Summary = None,
    fetch_only: FetchOnly = False,
    withdraw: Withdraw = False,
    diverge_from: DivergeFrom = None,
) -> None:
    r"""Publish a dated snapshot and update the stage's latest snapshot.

    By default, publish all architectures to the dev remote. Use --local to prepare a snapshot without uploading it.
    Specifying --output alone still publishes the snapshot.

    Repositories go to repos/<release>/<stage>/<date>/. They must be self-contained. xcraft builds or fetches
    project packages and includes their locked runtime dependencies and configured extras.

    If \[iso] defines installer packages, xcraft also publishes full and netinstall ISOs under
    isos/<release>/<stage>/<date>/ on supported architectures. It can reuse cached or uploaded ISOs. Builds and ISOs
    for emulated architectures must already be available.

    The stable stage requires a clean checkout and --locked --fetch-only without --dev. Review package withdrawals
    and missing commits before overriding any checks.
    """
    if withdraw and only == "isos":
        msg = "--withdraw applies only to repositories. Omit it when publishing ISOs alone."
        raise typer.BadParameter(msg)
    if dev is not None:
        check_dev_ident(dev, "--dev")
    links.check_none(project := prepared_project(locked=locked, arch=None if arch == "all" else arch), "publishing")
    if stage is not None:
        project = staged(project, stage)
    project.promoted = fetch_only and locked and dev is None
    _check_promotion(project, promotion=project.promoted)
    # signed always: by --key, [sign] or the developer's key, which a local snapshot, or one of the dev bucket, makes
    # when there is none
    try:
        signer = snapshot_signer(project, local=local, dev_key=dev_key, key=key, dev_storage=not local and to == "dev")
    except SigningError as e:
        raise typer.BadParameter(str(e)) from None
    sign_builds(project, key, final=False, signer=signer)  # before the platforms, which copy it
    signer = run_signer(project)
    platforms = project.all_platforms() if arch == "all" or (arch is None and not local) else [project]
    if arch is None and len(platforms) < len(others := project.all_platforms()):
        warn(
            f"This local snapshot includes only {project.arch}. Excluded: "
            f"{', '.join(p.arch for p in others if p.arch != project.arch)}. Nothing will be published. "
            "Add --arch all to include all architectures."
        )
    if not local and only != "isos":
        check_architectures(project, platforms)
    storage = None if local else remote_storage(project, to)
    if not project.config.publish.release:
        msg = "No release configured for publication. Check [publish] in xcraft.toml."
        raise typer.BadParameter(msg)
    with_isos = _iso_platforms(project, platforms, only)
    # the release users have: only a promotion of a commit, see _check_promotion(), never withdrawing packages
    stable = bool(storage) and project.config.publish.is_stable(to)
    if stable and not (project.promoted and branches.git(project, "rev-parse", "-q", "--verify", "HEAD")):
        msg = (
            f"The stable stage {project.config.publish.stage} accepts only promotions from a clean Git checkout. "
            "Keep the same destination. Add --locked --fetch-only and omit --dev."
        )
        raise typer.BadParameter(msg)
    if stable and withdraw:
        msg = f"The stable stage {project.config.publish.stage} never allows package withdrawals. Omit --withdraw."
        raise typer.BadParameter(msg)
    with project.exclusive():
        update_build_ids(project)  # the final builds are numbered by them, or checked as recorded for a promotion
        if project.promoted and storage:  # before anything is written, the latest snapshot republished too
            signed = storage.model_copy(update={"trusted_keys": [signer.key]})
            _check_promoted_builds(platforms, *([] if to == "main" else [signed]))
        check_emulated_isos(with_isos, storage, signer=signer, dev=dev)  # before the snapshot, long to make for nothing
        dest = (output or project.used("publish")).absolute()
        build = only != "isos" and project.config.publish.build
        uploader = Uploader(project, storage, signer, build, dev=dev is not None) if storage else None
        if uploader and dev is None:  # the latest snapshot republished too
            kinds = [*(["repos"] if only != "isos" else []), *(["isos"] if with_isos else [])]
            # any history in the storage of the developers
            uploader.check_history(kinds if to != "dev" else [], diverge_from or [], stable=stable)
        # the latest snapshot republished, but in dev mode: each run makes its development builds
        if (
            uploader
            and output is None
            and dev is None
            and (name := uploader.republish(platforms, only=only, isos=with_isos))
        ):
            if summary:
                keys = [] if only == "isos" else [(p, cache_keys(p)) for p in platforms]
                _write_summary(summary, uploader, keys, name, isos=bool(with_isos))
            uploader.expire()
            return
        console.print("Assembling the snapshot")
        built, stored, checkout = snapshot(
            platforms,
            dest,
            signer=signer,
            storage=storage,
            build=build,
            dev=dev,
            keep=dev is not None,
            build_missing=not fetch_only,
        )
        _check_locked()
        # copied in the storage rather than uploaded, by their keys, once the snapshot is made
        isos, repository, iso_keys = pushed_snapshot_isos(
            with_isos, dest, checkout, storage, stored, signer=signer, dev=dev, fetch_only=fetch_only
        )
        if storage and output is not None:  # all of it, in the directory asked: the ISOs pushed too, signed
            files = stored | repository | {f"{ISO_DIR}/{f}": s for f, s in isos.items()}
            for repo in sorted({path.rsplit("/", 1)[0] for path in files}):
                publisher.materialize(storage, dest, files, repo)
        if uploader:
            if only != "isos" and not withdraw:
                uploader.check_withdrawals(dest, stored | repository, stable=stable)
            publisher.check_checkout(project, checkout)  # which the keys of what is uploaded are computed from
            name, latest = uploader.snapshot_name(), []
            if only != "isos":
                write_snapshot_files(built, dest, uploader.storage, name, keep=dev is not None)
                latest.append(uploader.upload_snapshot(built, dest, name, iso_keys, stored=stored | repository))
            if with_isos:
                latest.append(uploader.upload_isos(dest, name, iso_keys, stored=isos))
            # once all the dated snapshots are: a failure before leaves all the latest ones as they were
            for make in latest:
                make()
            if summary:
                _write_summary(summary, uploader, [] if only == "isos" else built, name, isos=bool(with_isos))
            uploader.expire()
