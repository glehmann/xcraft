"""The builds pushed to the remote storage, and the copies from one storage to another, server-side."""

from __future__ import annotations

from typing import TYPE_CHECKING

from xcraft import links, remote, remote_pages, trees
from xcraft.cache import BUILD_FILES, build_path, cache_keys, cached_build, signed_build, untested
from xcraft.devbuilds import developed
from xcraft.display import activity, console
from xcraft.process import thread_pool
from xcraft.sources import package_archives, source_path

if TYPE_CHECKING:
    from xcraft.project import Project, Remote
    from xcraft.signing import Signer


def push_builds(
    project: Project, storage: Remote, packages: list[str] | None, *, signer: Signer | None, final: bool
) -> list[str]:
    """Upload the current builds of `packages`, all by default, signed by `signer`, signing again those of other keys,
    and return those not built: the final builds, but of the packages with development builds, unless `final`. The
    builds without the tests of their specs, see xcraft.cache.untested(), are not built for it.
    """
    links.check_none(project, "pushing builds")
    signer = trees.required_signer(signer)
    keys, skipped = cache_keys(project), set() if final else developed(project)
    if shown := sorted(skipped & {*(packages or project.packages)}):
        console.print(f"development builds, not pushed: {', '.join(shown)}")
    names = [name for name in packages or sorted(project.packages) if name not in skipped]
    paths = {name: build_path(project, name, keys[name], signer.key) for name in names}

    # first: a build of xcraft build --fetch=needed may be in the storage only
    with activity("checking the remote storage"), thread_pool(remote.REQUESTS) as pool:
        found = pool.map(
            lambda path: trees.tree_exists(storage, path, trusted=signer, signer=signer.key), paths.values()
        )
        present = [name for name, exists in zip(paths, found, strict=True) if exists]
    if without_tests := [n for n in paths if n not in present and untested(project, n, keys[n])]:
        console.print(f"built without their tests, with --nocheck, not pushed: {', '.join(without_tests)}")
    not_built = [
        n for n in paths if n not in present and (n in without_tests or not cached_build(project, n, keys[n]).exists())
    ]
    pushed = [name for name in paths if name not in present and name not in not_built]
    for name in pushed:
        with activity(f"uploading the build of {name}"):
            build = signed_build(project, name, keys[name], signer)
            trees.upload_tree(storage, paths[name], build, BUILD_FILES, signer=signer)
        console.print(f"[green]↑[/] {name}")
    if pushed:
        with activity("making the pages of the directories"):
            remote_pages.update_pages(project, storage, [f"{paths[name]}/" for name in pushed])
    console.print(f"{len(pushed)} pushed, {len(present)} already in the remote storage")
    return not_built


def copy_packages(
    project: Project, source: Remote, storage: Remote, packages: list[str] | None = None, *, builds: bool = True
) -> None:
    """Copy from `source` to `storage`, server-side, the source archives and the final builds of `packages`, all those
    of the checkout by default, `storage` does not have, those signed by a key it trusts: the builds of a maintenance
    branch, made in private, released as they are, or those of the release it starts from, which its private bucket
    has as well, see docs/embargo-design.md. Without `builds`, the source archives only, of the packages of all the
    architectures by default, without preparing the project.
    """
    names = packages or sorted(project.packages if builds else project.package_dirs)
    archives = sorted(source_path(*archive) for archive in package_archives(project, names))
    with activity("checking the remote storages"):
        archives = sorted(remote.existing(source, sorted(set(archives) - remote.existing(storage, archives))))
    if archives:
        with activity(f"copying {len(archives)} source archives"):
            remote.transfer(storage, {path: remote.Located(source, path) for path in archives})
    keys, trusted = (
        cache_keys(project) if builds else {},
        source.model_copy(update={"trusted_keys": storage.trusted_keys}),
    )
    paths = {
        (name, fingerprint): build_path(project, name, keys[name], fingerprint)
        for name in names
        if name in keys
        for fingerprint in storage.trusted_keys
    }
    with activity("checking the remote storages"), thread_pool(remote.REQUESTS) as pool:
        present = set(pool.map(lambda p: p if trees.tree_exists(storage, p) else None, paths.values()))
    copied = []
    for (name, fingerprint), path in paths.items():
        if path not in present:
            with activity(f"copying the build of {name}"):
                if trees.copy_tree(trusted, storage, path, signer=fingerprint):
                    copied.append(path)
                    console.print(f"[green]↑[/] {name}")
    if archives or copied:
        with activity("making the pages of the directories"):
            remote_pages.update_pages(
                project, storage, [*(f"{p.rsplit('/', 1)[0]}/" for p in archives), *(f"{p}/" for p in copied)]
            )
    console.print(f"{len(archives)} source archives and {len(copied)} builds copied")
