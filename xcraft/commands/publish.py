"""xcraft publish."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import typer

from xcraft import branches
from xcraft.buildenv import buildlock
from xcraft.buildenv.resolution import ISO_ARCHES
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
    subcommand_defaults,
)
from xcraft.display import console, warn
from xcraft.distribution import publish as publisher
from xcraft.distribution.iso import check_emulated_isos, check_iso_config, pushed_snapshot_isos
from xcraft.distribution.publish import ISO_DIR, REPO, snapshot, snapshot_tree
from xcraft.distribution.upload import Uploader, check_architectures, repo_file, write_snapshot_files
from xcraft.packaging import links
from xcraft.project import Project, Remote, StorageName
from xcraft.signing import SigningError, snapshot_signer
from xcraft.storage import remote, trees

app = typer.Typer(name="publish", subcommand_metavar="[COMMAND] [ARGS]...")

Local = Annotated[
    bool, typer.Option("--local", help="Only make the snapshot locally, in --output, without publishing it.")
]
Output = Annotated[Path | None, typer.Option(help="Directory of the local snapshot. .xcraft/publish/ by default.")]
PublishDev = Annotated[
    str | None,
    typer.Option(
        "--dev",
        metavar="NAME",
        rich_help_panel=VERSIONS,
        help="Publish in dev mode, like the CI of a pull request: with the development builds of NAME, see xcraft "
        "build --dev. They are files of the stage only, never pushed as builds; the final builds and upstream packages "
        "are copied from the main remote storage, all keeping the signatures of their builds, whose keys the stage "
        "has.",
        show_default=False,
    ),
]
Key = Annotated[
    str | None,
    typer.Option(
        "--key",
        metavar="FINGERPRINT",
        envvar="XCRAFT_KEY",
        help="GPG key to sign with. By default, the developer's key for the dev remote storage, and \\[sign] of "
        "xcraft.toml, or else the developer's key, for the others and --local.",
    ),
]
DevKey = Annotated[bool, typer.Option("--dev-key", help="Sign with the developer's key, for a test storage.")]
Stage = Annotated[
    str | None,
    typer.Option(
        "--stage",
        help="Stage to publish, like testing or a pull request's. \\[publish] stage of xcraft.toml by default, or "
        "else the user name.",
    ),
]
Summary = Annotated[
    Path | None,
    typer.Option(
        help="Write in this file, as Markdown, where the snapshot is published, how a host uses its repositories, and "
        "its development builds, like for the comment of a pull request. Not with --local, which publishes nothing.",
        show_default=False,
    ),
]
FetchOnly = Annotated[
    bool,
    typer.Option(
        "--fetch-only",
        help="Fail rather than build a package, or make an ISO, the remote storage misses: for a promotion, which "
        "publishes the builds of another stage. With --locked, the build IDs are those recorded, checked, never "
        "numbered again, like those of a maintenance branch deleted since.",
    ),
]
DivergeFrom = Annotated[
    list[str] | None,
    typer.Option(
        "--diverge-from",
        metavar="COMMIT",
        help="Publish though the checkout doesn't descend from COMMIT, that of the latest snapshot of the stage, as "
        "its signed inputs record it, once the fixes it omits are reviewed. Only the ancestry is waived.",
        show_default=False,
    ),
]
Withdraw = Annotated[
    bool,
    typer.Option(
        "--withdraw",
        help="Publish even when the snapshot withdraws packages of the latest one, on a stage without withdrawals, see "
        "\\[publish.stages] of xcraft.toml: by lower versions, or by other builds of theirs. Never on "
        "the stable stage, \\[publish.stable].",
    ),
]
Arch = Annotated[
    str | None,
    typer.Option(
        help="RPM architecture to publish, like aarch64, or all. By default, all of them, but for a --local "
        "snapshot, the one of $XCRAFT_ARCH, or the host's.",
        show_default=False,
        autocompletion=lambda incomplete: [a for a in [*complete_arch(incomplete), "all"] if a.startswith(incomplete)],
    ),
]


def _iso_platforms(project: Project, platforms: list[Project], only: str | None) -> list[Project]:
    """Return the `platforms` of the ISOs to publish, unless `only` the repos: those of the architectures with ISOs,
    when [iso] has the installer's packages.
    """
    if only == "isos" and not project.config.iso.installer:
        msg = "no ISO to publish: see [iso] in xcraft.toml"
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
    path: Path,
    project: Project,
    built: list[tuple[Project, dict[str, str]]],
    isos: list[str],
    storage: Remote,
    name: str,
) -> None:
    """Write in `path`, as Markdown, where the snapshot `name` is published, how a host uses its repositories, and the
    files of the development builds.
    """
    url = storage.url.rstrip("/")

    def link(tree: str, file: str) -> str:
        return f"[{file}]({url}/{quote(f'{tree}/{file}')})"

    lines = []
    if built:
        lines += [f"- Repositories: {url}/{snapshot_tree(project, 'repos', name)}/"]
    if isos:
        tree = snapshot_tree(project, "isos", name)
        lines += [f"- ISO: {link(tree, f)}" for f in sorted(isos)]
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


def _republished(
    uploader: Uploader, platforms: list[Project], only: str | None, isos: list[Project], summary: Path | None
) -> bool:
    """Publish the latest snapshot again, when it is made of the same, with a `summary`, and return whether it was."""
    project, storage = platforms[0], uploader.storage
    if not (name := uploader.republish(platforms, only=only, isos=isos)):
        return False
    if summary:
        trusted = publisher.trusted_key(project, uploader.signer)
        manifest = trees.read_manifest(storage, snapshot_tree(project, "isos", name), trusted=trusted) if isos else {}
        built = [] if only == "isos" else [(p, cache_keys(p)) for p in platforms]
        _write_summary(Path(summary), project, built, [f for f in manifest if f.endswith(".iso")], storage, name)
    return True


def _check_promotion(project: Project, *, promotion: bool) -> None:
    """Check a promotion, which publishes a commit as it is, its build IDs as recorded, see Project.promoted: from a
    checkout without changes; and a publication from a stage branch, stage/<release>/<stage>, which is one, of its
    release and stage.
    """
    if promotion and (commit := branches.commit(project)) and commit.endswith("-dirty"):
        msg = "a promotion publishes a commit as it is, but the checkout has changes"
        raise typer.BadParameter(msg)
    if not (target := branches.promoted_stage()):
        return
    branch = f"stage/{target[0]}/{target[1]}"
    if not promotion:
        msg = f"{branch} promotes its commit, which is published with --locked --fetch-only, without --dev"
        raise typer.BadParameter(msg)
    head = branches.git(project, "rev-parse", "-q", "--verify", "HEAD")
    if not head or branches.git(project, "status", "--porcelain") != "":
        msg = f"{branch} promotes its commit, but the checkout isn't a git checkout of it without changes"
        raise typer.BadParameter(msg)
    if (pushed := branches.pushed_commit()) and pushed != head:
        msg = f"{branch} promotes {pushed[:12]}, the commit pushed, but the checkout is {head[:12]}"
        raise typer.BadParameter(msg)
    if target != (project.config.publish.release, project.config.publish.stage):
        msg = (
            f"{branch} promotes to the stage {target[1]} of the release {target[0]}, but this publishes to "
            f"{project.config.publish.stage} of {project.config.publish.release}: see --stage, and [publish] release"
        )
        raise typer.BadParameter(msg)


def _check_promoted_builds(platforms: list[Project]) -> None:
    """Check that the main remote storage has the builds a promotion publishes, of the build IDs as recorded, on each
    of the `platforms`: whole, and signed by one of its trusted keys, whatever the local cache has. Its builds are those
    published, signed again by the key of another storage, like the release one.
    """
    main = remote.named_storage(platforms[0], "main", write=False)
    missing = [
        f"{name} +{key.partition('+')[2]} on {p.arch}"
        for p in platforms
        for name, key in cache_keys(p).items()
        if not publisher.main_signer(p, main, name, key)
    ]
    if missing:
        msg = (
            f"the main remote storage has no build of {', '.join(missing)} signed by a key it trusts, which a "
            "promotion publishes: push them, or promote a commit whose builds it has"
        )
        raise BuildError(msg)


def _publish(  # noqa: C901, PLR0912, PLR0915
    only: str | None,
    *,
    locked: bool,
    local: bool,
    output: Path | None,
    dev_key: bool,
    key: str | None,
    to: StorageName,
    stage: str | None,
    arch: str | None,
    dev: str | None,
    summary: Path | None,
    fetch_only: bool,
    withdraw: bool = False,
    diverge_from: list[str] | None = None,
) -> None:
    """Publish the repositories and the ISOs of a snapshot, or `only` one of them, with a `summary`; only of what the
    storage has with `fetch_only`, a promotion with `locked` too, see _check_promotion(); even withdrawing packages of
    the latest one with `withdraw`; even from a checkout that doesn't descend from the commit of the latest one, of
    `diverge_from`, see Uploader.check_history().
    """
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
    signer = project.signer
    platforms = project.all_platforms() if arch == "all" or (arch is None and not local) else [project]
    if arch is None and len(platforms) < len(others := project.all_platforms()):
        warn(
            f"only {project.arch} is published, not "
            f"{', '.join(p.arch for p in others if p.arch != project.arch)}: --arch all publishes them all"
        )
    if not local and only != "isos":
        check_architectures(project, platforms)
    storage = None if local else remote_storage(project, to)
    if not project.config.publish.release:
        msg = "no release to publish: see [publish] in xcraft.toml"
        raise typer.BadParameter(msg)
    with_isos = _iso_platforms(project, platforms, only)
    # the release users have: only a promotion of a commit, see _check_promotion(), never withdrawing packages
    stable = bool(
        (protected := project.config.publish.stable)
        and protected.stage == project.config.publish.stage
        and protected.storage == to
        and storage
    )
    if stable and not (project.promoted and branches.git(project, "rev-parse", "-q", "--verify", "HEAD")):
        msg = (
            f"{project.config.publish.stage} is the stable stage, which only the promotion of a commit publishes: "
            "xcraft publish --locked --fetch-only, without --dev, from a git checkout without changes"
        )
        raise typer.BadParameter(msg)
    if stable and withdraw:
        msg = f"--withdraw can't publish to {project.config.publish.stage}, the stable stage, which withdraws nothing"
        raise typer.BadParameter(msg)
    with project.exclusive():
        update_build_ids(project)  # the final builds are numbered by them, or checked as recorded for a promotion
        if project.promoted and storage:  # before anything is written, the latest snapshot republished too
            _check_promoted_builds(platforms)
        check_emulated_isos(with_isos, storage, signer=signer, dev=dev)  # before the snapshot, long to make for nothing
        # of ctx.params, which typer does not convert
        dest = (Path(output) if output else project.used("publish")).absolute()
        build = only != "isos" and project.config.publish.build
        uploader = Uploader(project, storage, signer, build, dev=dev is not None) if storage else None
        if uploader and dev is None and to != "dev":  # but in the storage of the developers
            kinds = [*(["repos"] if only != "isos" else []), *(["isos"] if with_isos else [])]
            uploader.check_history(kinds, diverge_from or [])
        if uploader and stable:  # even a divergent promotion, or the latest snapshot republished
            uploader.check_stable()
        # the latest snapshot republished, but in dev mode: each run makes its development builds
        if uploader and output is None and dev is None and _republished(uploader, platforms, only, with_isos, summary):
            uploader.expire()
            return
        console.print("assembling the snapshot")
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
                latest.append(uploader.upload_snapshot(built, dest, name, stored=stored | repository))
            if with_isos:
                latest.append(uploader.upload_isos(dest, name, iso_keys, stored=isos))
            # once all the dated snapshots are: a failure before leaves all the latest ones as they were
            for make in latest:
                make()
            if summary:
                _write_summary(
                    Path(summary),
                    project,
                    [] if only == "isos" else built,
                    sorted({f.name for f in (dest / ISO_DIR).glob("*.iso")} | {f for f in isos if f.endswith(".iso")})
                    if with_isos
                    else [],
                    uploader.storage,
                    name,
                )
            uploader.expire()


def _check_locked() -> None:
    """Fail, with --locked, on the dependencies the builds found that the lock of the builds does not have, before
    anything is published.
    """
    if buildlock.report_deferred():
        raise typer.Exit(1)


@app.callback(invoke_without_command=True)
@app.command(
    "repos", help="Publish repositories as repos/<release>/<stage>/<date>/, and as the stage's latest snapshot."
)
def everything(
    ctx: typer.Context,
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
    r"""Publish a snapshot of the distribution in the remote storage, as the latest one, for all the architectures.

    Without a command: its repositories, and its ISOs, when \[iso] in xcraft.toml has the installer's packages. It has
    all our packages, built or fetched first, and the upstream packages they need at runtime, and the extra ones of
    xcraft.toml, as locked, and it must be self-contained. Those of the architectures the host emulates are only
    fetched, built by native builders.
    """
    if ctx.invoked_subcommand:
        subcommand_defaults(ctx)
        return
    _publish("repos" if ctx.command.name == "repos" else None, **ctx.params)


@app.command()
def isos(
    ctx: typer.Context,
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
    diverge_from: DivergeFrom = None,
) -> None:
    """Publish full and netinstall installer ISOs as isos/<release>/<stage>/<date>/, and as the stage's latest ones.

    They are made for the architectures with ISOs, like xcraft iso, in the ISO directory of the snapshot, or taken when
    xcraft iso made them, cached or pushed: those of the architectures the host emulates are only taken.
    """
    _publish("isos", **ctx.params)
