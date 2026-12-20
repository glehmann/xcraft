"""Publishing the snapshots of xcraft.distribution.publish to the remote storage, as <kind>/<release>/<stage>/<name>/,
of repos or isos, copied as <kind>/<release>/<stage>/latest/.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from rich.markup import escape
from rpm_version import evr_compare

from xcraft import branches
from xcraft.buildenv import repodata
from xcraft.buildenv.localrepo import OUTPUT_MARKER
from xcraft.builds import buildid
from xcraft.builds.cache import BUILDS, BuildError, build_path, cache_keys
from xcraft.display import activity, console, warn
from xcraft.distribution import contents, metalink
from xcraft.distribution.iso import iso_inputs
from xcraft.distribution.publish import (
    ISO_DIR,
    REPO,
    StoredFile,
    published_packages,
    published_repos,
    snapshot_key,
    snapshot_tree,
    trusted_key,
)
from xcraft.distribution.released import COMMIT, INPUTS, SnapshotInputs, inputs_tree, published
from xcraft.process import sha256_of, thread_pool
from xcraft.signing import KEY_FILE, Signer, key_fingerprints, key_signer, repo_keys, signer_key_file
from xcraft.storage import pages, remote, trees

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from xcraft.buildenv.repodata import Entry
    from xcraft.project import Project, Remote, Retention

SUMS = "SHA256SUMS"
"""The checksums of the published ISOs, as sha256sum writes them, next to them."""
_VARIANTS = {"full": ".iso", "netinstall": "-netinstall.iso"}
"""The ends of the names of the ISOs of each variant, after their architecture."""


def repo_file(project: Project) -> str:
    """Return the name of the .repo file of the platform `project`, in its snapshots."""
    return f"{project.config.publish.name}-{project.config.publish.stage}-{project.arch}.repo"


def _key_files(files: list[str]) -> list[str]:
    return sorted(f for f in files if "/" not in f and f.startswith(KEY_FILE))


def _repo_files(
    platforms: list[Project], storage: Remote, name: str, key_files: list[str], *, keep: bool
) -> dict[str, str]:
    """Return the .repo file of each of the `platforms` of the snapshot `name` for the hosts, trusting the keys of
    `key_files`, and with `keep`, those of the repositories of xcraft.toml, whose packages keep their signatures.
    """
    project = platforms[0]
    tree = f"{storage.url.rstrip('/')}/{snapshot_tree(project, 'repos', name)}"
    keys = [f"{tree}/{f}" for f in key_files] + (repo_keys(project) if keep else [])
    publish = project.config.publish
    return {
        repo_file(platform): (
            f"[{publish.name}-{publish.stage}-{name}]\nname={publish.release} {publish.stage} {name}\n"
            f"baseurl={tree}/{REPO}/{platform.arch}/\nenabled=1\n"
            f"gpgcheck=1\nrepo_gpgcheck=1\ngpgkey={' '.join(keys)}\nmetadata_expire=0\n"
        )
        for platform in platforms
    }


def _delete_stale(storage: Remote, prefix: str, keep: set[str]) -> None:
    """Delete the files under `prefix` but those of `keep`, and the pages, written again after."""
    remote.delete(storage, [f"{prefix}/{p}" for p in remote.listing(storage, f"{prefix}/") if p not in keep])


def remove_trees(project: Project, storage: Remote, prefixes: list[str]) -> int:
    """Remove the directories `prefixes` with their pages, update the pages of their parents, and return the number of
    files removed. The manifests go first: an interrupted removal must not leave a tree trusted without all its files.
    """
    files = [f"{prefix}/{f}" for prefix in prefixes for f in remote.listing(storage, f"{prefix}/")]
    directories = {
        str(d) for f in files for d in PurePosixPath(f).parents if any(f"{d}/".startswith(f"{p}/") for p in prefixes)
    }
    manifests = [f for f in files if f.endswith(f"/{trees.MANIFEST}")]
    remote.delete(storage, manifests)
    remote.delete(
        storage, [f for f in files if f not in manifests] + [f"{d}/{remote.INDEX}" for d in sorted(directories)]
    )
    parents = sorted({f"{PurePosixPath(prefix).parent}/" for prefix in prefixes})
    pages.update_pages(project, storage, parents)
    return len(files)


_DATED = re.compile(r"(\d{4}-\d{2}-\d{2})(\.\d+)?")
"""The name of a dated snapshot: the day of its publication, with a suffix after the first one of the day."""


def expired_snapshots(names: set[str], complete: set[str], days: int, today: date) -> list[str]:
    """Return the snapshots of `names` published more than `days` ago, but the latest of those `complete`: not an
    incomplete one, whose upload failed.
    """
    dated = {name: m for name in names if (m := _DATED.fullmatch(name))}
    newest = max(
        dated.keys() & complete, key=lambda n: (dated[n][1], int(dated[n][2][1:] if dated[n][2] else 1)), default=None
    )
    return sorted(n for n, m in dated.items() if n != newest and (today - date.fromisoformat(m[1])).days > days)


def _source(path: str) -> bool:
    return path.split("/")[1] == "Source"


def _name_arch(entry: Entry) -> tuple[str, str]:
    name, _, arch = repodata.nevra(entry)
    return name, arch


def _not_newer(older: dict[str, Entry], entries: dict[str, Entry], latest: str) -> dict[str, Entry]:
    """Return the `older` packages of the latest snapshot of a cumulative stage, but the binary ones newer than a
    version of the same package and architecture in `entries`, telling them withdrawn: the hosts would install them
    rather than it.
    """
    current: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for f, e in entries.items():
        if not _source(f):
            name, evr, arch = repodata.nevra(e)
            current.setdefault((f.rsplit("/", 1)[0], name), []).append((evr, arch))

    def newer(f: str, entry: Entry) -> bool:
        name, evr, arch = repodata.nevra(entry)
        return any(
            ("noarch" in (arch, other) or arch == other) and evr_compare(evr, version) > 0
            for version, other in current.get((f.rsplit("/", 1)[0], name), [])
        )

    if withdrawn := sorted(f for f, e in older.items() if not _source(f) and newer(f, e)):
        warn(
            f"{escape(', '.join(withdrawn))} are newer than the versions published, so they are withdrawn from {latest}"
        )
    return {f: e for f, e in older.items() if f not in withdrawn}


def check_versions(
    previous: dict[str, dict[str, Entry]],
    current: dict[str, dict[str, Entry]],
    latest: str,
    same: Callable[[str, Entry, Entry], bool],
    allowed: str,
) -> None:
    """Raise unless the binary packages `current` keep those of `previous`, of the latest snapshot, by repository and
    pkgid, which is their SHA-256: a package whose versions of the same architecture, or noarch, are all lower, as rpm
    sorts them, which the hosts would not install, or the version rpm compares as equal of another build, one number
    given to two builds. Two packages of different SHA-256 are the same build when `same`, of their repository, tells
    it, like when they are signed by other keys. The error tells what `allowed` it.
    """
    versions: dict[tuple[str, str], list[tuple[str, str, str, Entry]]] = {}
    for repo, entries in current.items():
        for pkgid, entry in entries.items():
            name, evr, arch = repodata.nevra(entry)
            versions.setdefault((repo, name), []).append((evr, arch, pkgid, entry))
    lowered, rebuilt = set(), set()
    for repo, entries in previous.items():
        for pkgid, entry in entries.items():
            name, evr, arch = repodata.nevra(entry)
            if arch == "src" or not (
                found := [v for v in versions.get((repo, name), []) if arch == v[1] or "noarch" in (arch, v[1])]
            ):
                continue
            if any(evr_compare(evr, e) == 0 and p != pkgid and not same(repo, entry, c) for e, _, p, c in found):
                rebuilt.add(f"{name}-{evr}.{arch}")
            elif all(evr_compare(evr, version) > 0 for version, _, _, _ in found):
                lowered.add(f"{name}-{evr}.{arch}")
    problems = [f"it has lower versions than {', '.join(sorted(lowered))}"] if lowered else []
    problems += (
        [f"it has other builds of {', '.join(sorted(rebuilt))}, so one number is given to two builds"]
        if rebuilt
        else []
    )
    if problems:
        msg = f"the new snapshot withdraws packages of {latest}: {'; '.join(problems)}. {allowed}"
        raise BuildError(msg)


def _repos(manifest: dict[str, str]) -> list[str]:
    return sorted(f.removesuffix("/repodata/repomd.xml") for f in manifest if f.endswith("/repodata/repomd.xml"))


def _metadata(manifest: dict[str, str]) -> set[str]:
    return {f for f in manifest if "/repodata/" in f}


def _check_read(files: dict[str, str], known: dict[str, tuple[Entry, str]], tree: str, loss: str) -> None:
    """Raise when the metadata of packages of `files` cannot be read in `tree`, telling the `loss`."""
    if unread := sorted(f for f, d in files.items() if f.endswith(".rpm") and d not in known):
        msg = f"the metadata of {', '.join(unread)} can't be read in {tree}, so {loss}"
        raise BuildError(msg)


def kept_versions(
    older: dict[str, tuple[str, str]],
    left: dict[str, datetime],
    current: set[tuple[str, str, str]],
    retention: Retention,
    now: datetime,
) -> set[str]:
    """Return the `older` binary packages that the latest snapshot of a cumulative stage keeps with the `retention` of
    the stage: those that `left` it `days` ago at most, and the `keep` newest ones of the packages it has, however old.
    """
    by_package: dict[tuple[str, str, str], list[str]] = {}
    for path, (name, arch) in older.items():
        by_package.setdefault((path.rsplit("/", 1)[0], name, arch), []).append(path)
    kept = set()
    for package, paths in by_package.items():
        newest = sorted(paths, key=lambda p: (left[p], p), reverse=True)
        protected = newest[: retention.keep - 1] if package in current else []
        kept |= {p for p in paths if p in protected or retention.days is None or (now - left[p]).days <= retention.days}
    return kept


def check_architectures(project: Project, platforms: list[Project]) -> None:
    """Raise unless the repositories of `platforms` are of all the architectures of `project` when its stage keeps older
    versions: the latest snapshot would lose the metadata of the others.
    """
    others = sorted({p.arch for p in project.all_platforms()} - {p.arch for p in platforms})
    if others and project.config.publish.current().retention is not None:
        msg = (
            "the stage keeps older versions, so publishing only some architectures would drop the metadata of "
            f"{', '.join(others)} from the latest snapshot: publish all the architectures, without --arch"
        )
        raise BuildError(msg)


def _batches(files: list[str]) -> list[list[str]]:
    """Return `files` in the batches to write one after the other: the packages, the metadata listing them, then
    repomd.xml with its signature, as close as can be.
    """
    last = [f for f in files if f.endswith(("/repomd.xml", "/repomd.xml.asc"))]
    return [
        [f for f in files if f.endswith(".rpm")],
        [f for f in files if not f.endswith(".rpm") and f not in last],
        last,
    ]


def _manifest(src: Path, stored: dict[str, StoredFile]) -> dict[str, str]:
    """Return the SHA-256 of the files of `src`, but the ISOs, and of those of `stored` not there, by path."""
    local = {
        f.relative_to(src).as_posix(): sha256_of(f)
        for f in sorted(src.rglob("*"))
        if f.is_file() and f.name != OUTPUT_MARKER and not f.is_relative_to(src / ISO_DIR)
    }
    return local | {f: file.digest for f, file in stored.items() if f not in local}


@dataclass
class Uploader:
    """Publishing the snapshots of the stage of `project` to `storage`, signed by `signer`, if any."""

    project: Project
    storage: Remote
    signer: Signer | None
    build: bool
    dev: bool = False
    """Whether the snapshots are of dev mode, whose packages keep the signatures of their builds."""
    _told: set[str] = field(default_factory=set, init=False)
    """The files lost by the storage told already, see _stored()."""

    @property
    def _signing(self) -> Signer | None:
        """The key signing the trees: the snapshot's, or that of xcraft.toml."""
        return self.signer or key_signer(self.project)

    @property
    def _trusted(self) -> Signer | None:
        return trusted_key(self.project, self.signer)

    def snapshot_name(self) -> str:
        """Return the name of a new snapshot: today's date, with the first suffix used neither by the repositories nor
        the ISOs, by their manifests or the metadata, uploaded before their manifest.
        """
        day = datetime.now(UTC).date().isoformat()
        for name in (day, *(f"{day}.{n}" for n in range(2, 1000))):
            repos, isos = snapshot_tree(self.project, "repos", name), snapshot_tree(self.project, "isos", name)
            if not any(
                remote.exists(self.storage, path)
                for path in (
                    f"{repos}/{trees.MANIFEST}",
                    f"{repos}/{REPO}/Source/repodata/repomd.xml",
                    f"{isos}/{trees.MANIFEST}",
                )
            ):
                return name
        msg = f"too many snapshots on {day}"
        raise BuildError(msg)

    def check_history(self, kinds: list[str], diverging: list[str]) -> None:
        """Check that the checkout descends from the commit of what hosts may get from the latest snapshot of the stage,
        of each of `kinds`, see _published_commit(): the published history is kept, by reverts or corrections. Only a
        commit of `diverging`, acknowledged once the fixes the checkout omits are reviewed, waives the ancestry, and
        nothing else. Out of git, there is no history to keep.
        """
        if not (head := branches.git(self.project, "rev-parse", "-q", "--verify", "HEAD")):
            return
        for kind in kinds:
            latest = snapshot_tree(self.project, kind, "latest")
            if not (commit := self._published_commit(latest)):
                continue
            if commit in diverging:
                warn(f"{latest} is of {commit[:12]}, which the checkout may not descend from, as acknowledged")
            elif branches.git(self.project, "merge-base", "--is-ancestor", commit.removesuffix("-dirty"), head) is None:
                msg = (
                    f"{latest} is of {commit[:12]}, which the checkout doesn't descend from: the published history is "
                    "kept, by reverts or corrections, or the fixes the checkout omits are reviewed, and acknowledged "
                    f"with --diverge-from {commit}"
                )
                raise BuildError(msg)

    def _published_commit(self, latest: str) -> str | None:
        """Return the commit of what hosts may get from the latest snapshot `latest`, as its signed inputs and manifest
        record it, see released.published(): a full commit ID, a commit of the checkout. None for a first publication,
        or one out of git, or before the commits were recorded. A publication interrupted, whose commit hosts may have
        a part of, is only completed, by a publication of its commit. Raise otherwise, like for one whose commit isn't
        recorded, by an older xcraft, and when the latest snapshot has no trusted inputs.
        """
        if not (inputs := self._read_inputs(latest)):
            if remote.listing(self.storage, f"{latest}/") or remote.listing(self.storage, f"{inputs_tree(latest)}/"):
                msg = (
                    f"{latest} has no inputs that a trusted key signs, or readable ones, so the commit hosts may have "
                    "can't be verified: restore them, or publish the stage from a storage that has them"
                )
                raise BuildError(msg)
            return None
        commit, interrupted = published(inputs, trees.read_manifest(self.storage, latest, trusted=self._trusted))
        if interrupted and not inputs.pending:
            msg = (
                f"the publication of {latest} was interrupted, and its signed inputs don't record its commit, which "
                "hosts may have a part of, so it can't be verified: repair its inputs, signed, with the commit and the "
                "manifest of what it has"
            )
            raise BuildError(msg)
        if interrupted and branches.commit(self.project) != commit:
            msg = (
                f"the publication of {latest} from {commit} was interrupted, and hosts may have a part of it: publish "
                "that commit again first, to complete it"
            )
            raise BuildError(msg)
        if not commit:
            warn(f"{latest} records no commit, published out of git, or before the commits were recorded")
            return None
        if not COMMIT.fullmatch(base := commit.removesuffix("-dirty")):
            msg = f"{latest} records {commit!r} as its commit, which isn't a full commit ID, so it can't be verified"
            raise BuildError(msg)
        if branches.git(self.project, "rev-parse", "-q", "--verify", f"{base}^{{commit}}") != base:
            msg = f"{latest} is of {commit}, which isn't a commit of the checkout, so it can't be verified: fetch it"
            raise BuildError(msg)
        return commit

    def check_stable(self) -> None:
        """Check that the checkout keeps the build numbers of the latest snapshot of the stable stage, which hosts
        never see go back, see buildid.check_published_numbers(): of its commit, as its signed inputs record it, see
        _published_commit(). Raise when it can't be verified, but for a first publication.
        """
        latest = snapshot_tree(self.project, "repos", "latest")
        if not (commit := self._published_commit(latest)):
            if remote.listing(self.storage, f"{latest}/"):
                msg = f"{latest} records no commit, so the build numbers it published can't be checked"
                raise BuildError(msg)
            return
        if commit.endswith("-dirty"):
            msg = f"{latest} is of {commit}, with changes, so the build numbers it published can't be checked"
            raise BuildError(msg)
        buildid.check_published_numbers(self.project, commit)

    def check_withdrawals(self, dest: Path, stored: Mapping[str, StoredFile], *, stable: bool = False) -> None:
        """Raise when the snapshot in `dest`, whose packages are there or in `stored`, withdraws packages of the latest
        one on a stage without withdrawals, see check_versions(), or when the latest one cannot be read to check it.
        On the `stable` stage, --withdraw does not publish it anyway.
        """
        if self.project.config.publish.current().withdrawals:
            return
        latest = snapshot_tree(self.project, "repos", "latest")
        anyway = "The stable stage never withdraws them" if stable else "--withdraw publishes the new snapshot anyway"
        manifest = trees.read_manifest(self.storage, latest, trusted=self._trusted)
        inputs = self._read_inputs(latest)
        if inputs and inputs.pending and published(inputs, manifest)[1]:
            # interrupted: only its pending commit completes it, checked against the snapshot it replaces, whose files
            # its signed inputs have, as that publication was
            if inputs.pending != branches.commit(self.project):
                msg = (
                    f"the publication of {latest} from {inputs.pending} was interrupted, and hosts may have a part of "
                    "it: publish that commit again first, to complete it"
                )
                raise BuildError(msg)
            manifest = inputs.files
        # not the first publication, without a trusted manifest, like after a publication interrupted by an older xcraft
        elif not manifest and remote.listing(self.storage, f"{latest}/"):
            msg = (
                f"{latest} has files but no trusted manifest, so the withdrawals of its packages by the new snapshot "
                f"can't be checked. {anyway}"
            )
            raise BuildError(msg)
        # those the storage lost too, which the hosts may have
        repos = published_repos(self.project, self.storage, self.signer, latest, manifest, lost=True)
        if unread := sorted(repo for repo, entries in repos.items() if entries is None):
            msg = (
                f"the metadata of {', '.join(unread)} in {latest} can't be read, so the withdrawals of their packages "
                f"by the new snapshot can't be checked. {anyway}"
            )
            raise BuildError(msg)

        def header(path: str | Path | remote.Located, entry: Entry) -> bytes | None:
            if not (where := repodata.header_range(entry)) or where[1] <= where[0]:
                return None
            if isinstance(path, Path):
                with path.open("rb") as f:
                    f.seek(where[0])
                    return data if len(data := f.read(where[1] - where[0])) == where[1] - where[0] else None
            storage, path = path if isinstance(path, remote.Located) else (self.storage, path)
            return remote.byte_range(storage, path, *where)

        def same(repo: str, previous: Entry, current: Entry) -> bool:
            """Return whether two packages are the same build, signed by other keys: of the same header, which the
            signatures are not part of.
            """
            name = PurePosixPath(repodata.location(current)).name
            local = dest / repo / repodata.location(current)
            path = local if local.is_file() else (found.path if (found := stored.get(f"{repo}/{name}")) else None)
            return bool(
                path is not None
                and (theirs := header(f"{latest}/{repo}/{repodata.location(previous)}", previous))
                and theirs == header(path, current)
            )

        current = {
            repo.parent.relative_to(dest).as_posix(): repodata.read(repo.parent) or {}
            for repo in dest.glob("**/repodata")
        }
        check_versions({repo: entries or {} for repo, entries in repos.items()}, current, latest, same, anyway)

    def expire(self) -> None:
        """Remove the dated snapshots of the stage older than its snapshot_days, but the latest complete one."""
        if not (days := self.project.config.publish.current().snapshot_days):
            return
        today, snapshots = datetime.now(UTC).date(), []
        for kind in ("repos", "isos"):
            stage = snapshot_tree(self.project, kind, "")
            names = remote.subdirectories(self.storage, stage)
            complete = {n for n in names if remote.exists(self.storage, f"{stage}{n}/{trees.MANIFEST}")}
            snapshots += [snapshot_tree(self.project, kind, n) for n in expired_snapshots(names, complete, days, today)]
        if snapshots:
            with activity(f"removing the {len(snapshots)} snapshots published more than {days} days ago", log=True):
                remove_trees(self.project, self.storage, snapshots)
            console.print(f"removed {', '.join(snapshots)}, published more than {days} days ago")

    def republish(self, platforms: list[Project], *, only: str | None, isos: list[Project]) -> str | None:
        """Publish the latest snapshot again as a new one, by copies in the storage, when it is trusted and made of the
        same, and return its name: its repositories with .repo files of their own.
        """
        wanted = self._inputs(platforms, only, isos)
        sources = {kind: found for kind, keys in wanted.items() if (found := self._republishable(kind, keys))}
        if not wanted or len(sources) != len(wanted):
            return None
        name, latest = self.snapshot_name(), []
        for i, (kind, (source, manifest)) in enumerate(sources.items()):
            # all assembled again, as `name`, with its own .repo files, and metalinks to its own repomd.xml
            with self.project.tmp_dir("snapshot-files") as work:
                try:
                    if kind == "repos":
                        for f, text in _repo_files(
                            platforms, self.storage, name, _key_files(list(manifest)), keep=False
                        ).items():
                            (work / f).write_text(text)
                        for repo, repomd in self._repomds(source, manifest).items():
                            (work / repo / "repodata").mkdir(parents=True)
                            (work / repo / "repodata/repomd.xml").write_bytes(repomd)
                    stored = {f: StoredFile(f"{source}/{f}", d) for f, d in manifest.items()}
                    latest.append(self._upload(work, kind, name, inputs=wanted[kind], stored=stored))
                except (BuildError, remote.RemoteError) as e:  # a file missing in the latest snapshot
                    warn(f"the published {kind} cannot be republished: {escape(str(e))}")
                    for copied in list(sources)[: i + 1]:
                        _delete_stale(self.storage, snapshot_tree(self.project, copied, name), set())
                    return None
        for make in latest:  # once all are: the latest ones stay as they were otherwise
            make()
        console.print("republished the matching snapshot, rather than assembling it again")
        return name

    def _inputs(self, platforms: list[Project], only: str | None, isos: list[Project]) -> dict[str, dict[str, str]]:
        """Return the input keys of the snapshot to publish, by kind: of its repositories and its ISOs."""
        wanted = {}
        if only != "isos":
            wanted["repos"] = {
                p.arch: snapshot_key(p, cache_keys(p), signer=self.signer, build=self.build, dev=self.dev)
                for p in platforms
            }
        if isos:
            wanted["isos"] = {name: key for p in isos for name, key in iso_inputs(p, signer=self.signer).items()}
        return wanted

    def _read_inputs(self, latest: str) -> SnapshotInputs | None:
        with self.project.tmp_dir("snapshot-inputs") as work:
            try:
                if not trees.download_tree(self.storage, inputs_tree(latest), work / "inputs", trusted=self._trusted):
                    return None
                return SnapshotInputs.model_validate_json((work / "inputs" / INPUTS).read_bytes())
            except (OSError, ValueError, remote.RemoteError):
                return None

    def _republishable(self, kind: str, keys: dict[str, str]) -> tuple[str, dict[str, str]] | None:
        """Return the latest snapshot of `kind`, with its manifest, when it was made from the input `keys`: the latest
        tree, or the dated snapshot of a cumulative stage, whose latest tree has older versions too.
        """
        latest = snapshot_tree(self.project, kind, "latest")
        if not (inputs := self._read_inputs(latest)):
            return None
        manifest = trees.read_manifest(self.storage, latest, trusted=self._trusted)
        if not manifest or inputs.keys != keys or inputs.files != manifest:
            return None
        if not inputs.snapshot:
            return latest, manifest
        tree = snapshot_tree(self.project, kind, inputs.snapshot)
        return (tree, dated) if (dated := trees.read_manifest(self.storage, tree, trusted=self._trusted)) else None

    def _record_pending(self, latest: str) -> None:
        """Record the commit of the checkout as that of the publication replacing the latest snapshot `latest`, in its
        signed inputs, before it changes what hosts may get, see SnapshotInputs.pending: after that of a publication
        interrupted, which hosts may have, see released.published(). Inputs that no trusted key signs stay, which the
        publication of a cumulative stage refuses, see _previous().
        """
        if not (inputs := self._read_inputs(latest)):
            if remote.exists(self.storage, f"{inputs_tree(latest)}/{trees.MANIFEST}"):
                return
            inputs = SnapshotInputs(keys={}, files={})
        commit = published(inputs, trees.read_manifest(self.storage, latest, trusted=self._trusted))[0]
        self._upload_inputs(
            latest, inputs.model_copy(update={"commit": commit, "pending": branches.commit(self.project)})
        )

    def _write_inputs(
        self,
        latest: str,
        keys: dict[str, str],
        manifest: dict[str, str],
        snapshot: str | None = None,
        left: dict[str, str] | None = None,
        retired: dict[str, str] | None = None,
    ) -> None:
        """Write what the latest snapshot `latest` was made from, and, of a cumulative stage, its dated `snapshot`, when
        each older version `left` it, and when each key kept for them was `retired`.
        """
        inputs = SnapshotInputs(
            keys=keys,
            files=manifest,
            commit=branches.commit(self.project),
            snapshot=snapshot,
            left=left or {},
            retired=retired or {},
        )
        self._upload_inputs(latest, inputs)

    def _upload_inputs(self, latest: str, inputs: SnapshotInputs) -> None:
        with self.project.tmp_dir("snapshot-inputs") as work:
            (work / INPUTS).write_text(inputs.model_dump_json())
            trees.upload_tree(self.storage, inputs_tree(latest), work, [INPUTS], signer=self._signing)

    def _repomds(self, tree: str, manifest: dict[str, str]) -> dict[str, bytes]:
        repomds = {}
        with self.project.tmp_dir("repomd") as work:
            for repo in _repos(manifest):
                path = f"{repo}/repodata/repomd.xml"
                if not remote.download(self.storage, f"{tree}/{path}", work / path) or (
                    sha256_of(work / path) != manifest[path]
                ):
                    msg = f"{tree}/{path} is missing or corrupted in the storage"
                    raise BuildError(msg)
                repomds[repo] = (work / path).read_bytes()
        return repomds

    def _metalinks(self, tree: str, repomds: dict[str, bytes], previous: dict[str, str]) -> dict[str, str]:
        """Return the metalinks of the repositories of the snapshot `tree`, by path: on the mirrors of the stage first,
        for its latest snapshot, then on our server, with the repomd.xml of the `previous` latest snapshot as
        alternates.
        """
        if self.storage.private:  # which the hosts do not read
            return {}
        latest = tree.endswith("/latest")
        servers = [*(self.project.config.publish.current().mirrors if latest else []), self.storage.url]
        links = {}
        with self.project.tmp_dir("metalinks") as work:
            for repo, repomd in repomds.items():
                path = f"{repo}/repodata/{metalink.FILE}"
                before = None
                if path in previous and remote.download(self.storage, f"{tree}/{path}", work / path):
                    before = (work / path).read_text() if sha256_of(work / path) == previous[path] else None
                urls = [f"{server.rstrip('/')}/{tree}/{repo}/repodata/repomd.xml" for server in servers]
                links[path] = metalink.text(urls, repomd, before)
        return links

    def _stored(self, tree: str, manifest: dict[str, str]) -> dict[str, str]:
        """Return the files of the `manifest` of `tree` the storage has, telling once those it lost."""
        stored = set(remote.listing(self.storage, f"{tree}/")) if manifest else set()
        if lost := sorted(manifest.keys() - stored - self._told):
            self._told.update(lost)
            warn(f"the storage lost {escape(', '.join(lost))} in {tree}")
        return {f: digest for f, digest in manifest.items() if f in stored}

    def _update_latest(
        self, kind: str, tree: str, manifest: dict[str, str], keys: dict[str, str], on_line: Callable[[str], None]
    ) -> None:
        """Make the snapshot `tree` the latest one of `kind` of an exact stage, writing only the files changed, or that
        the storage lost. It is without its manifest while it changes: a latest snapshot left incomplete is copied
        entirely next time.
        """
        latest = snapshot_tree(self.project, kind, "latest")
        previous = self._stored(latest, trees.read_manifest(self.storage, latest, trusted=self._trusted))
        with self.project.tmp_dir("latest") as work:
            links = (
                self._metalinks(latest, self._repomds(tree, manifest), previous) | self._latest_repo_files(manifest)
                if kind == "repos"
                else {}
            )
            for path, text in links.items():
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                (work / path).write_text(text)
            files = manifest | {path: sha256_of(work / path) for path in links}
            changed = {f: work / f if f in links else f"{tree}/{f}" for f in files if previous.get(f) != files[f]}
            if files != previous:
                remote.delete(self.storage, [f"{latest}/{trees.MANIFEST}"])
                self._write(latest, files, changed, on_line, lingering=_metadata(previous))
        self._write_inputs(latest, keys, files)

    def _update_cumulative(
        self,
        tree: str,
        name: str,
        manifest: dict[str, str],
        keys: dict[str, str],
        retention: Retention,
        on_line: Callable[[str], None],
    ) -> None:
        """Make the snapshot `tree` the latest one of the cumulative stage, with the older versions of the previous one
        that its `retention` keeps, and the metadata of all.

        A package of the snapshot replaces an older one of the same path. The older ones leave it when the storage lost
        them, an interrupted publication replaced them, they are newer than the version of the snapshot, which the hosts
        would install instead, or their repositories are no longer published.
        """
        latest, now = snapshot_tree(self.project, "repos", "latest"), datetime.now(UTC).replace(microsecond=0)
        listed_before, inputs, complete = self._previous(latest)
        previous = self._stored(latest, listed_before)
        known = published_packages(self.project, self.storage, self.signer, latest, previous)[0] if previous else {}
        new = published_packages(self.project, self.storage, self.signer, tree)[0]
        _check_read(manifest, new, tree, "these packages can't be listed in the metadata of the repositories")
        entries = {f: new[d][0] for f, d in manifest.items() if f.endswith(".rpm")}
        if replaced := sorted(f for f, d in previous.items() if f in manifest and d != manifest[f] and f in entries):
            warn(f"{escape(', '.join(replaced))} have other contents than in the latest snapshot, under the same names")
        repos = _repos(manifest)
        olds = {
            f: d
            for f, d in previous.items()
            if f.endswith(".rpm") and f not in manifest and f.rsplit("/", 1)[0] in repos
        }
        _check_read(olds, known, latest, "these older versions can't be kept")
        older = _not_newer({f: known[d][0] for f, d in olds.items()}, entries, latest)
        left = {f: datetime.fromisoformat(inputs.left[f]) if f in inputs.left else now for f in older}
        current = {(f.rsplit("/", 1)[0], *_name_arch(e)) for f, e in entries.items() if not _source(f)}

        def keep(excluded: set[str]) -> set[str]:
            binaries = {f: _name_arch(e) for f, e in older.items() if not _source(f) and f not in excluded}
            kept = kept_versions(binaries, left, current, retention, now)
            srpms = {(f.split("/")[0], repodata.sourcerpm(older[f])) for f in kept}
            sources = {f for f in older if _source(f) and (f.split("/")[0], f.rsplit("/", 1)[1]) in srpms}
            return (kept | sources) - excluded

        kept = self._intact(latest, keep, previous, complete=complete)
        files = {f: d for f, d in manifest.items() if "/repodata/" not in f} | {f: previous[f] for f in kept}
        sources: dict[str, str | Path] = {f: f"{tree}/{f}" for f in manifest}
        with self.project.tmp_dir("cumulative") as work:
            listed, unchanged = entries | {f: older[f] for f in kept}, []
            for repo in repos:
                packages = {f: d for f, d in files.items() if f.rsplit("/", 1)[0] == repo}
                # the same as listed, the metadata all there
                before = {f: d for f, d in listed_before.items() if f.startswith(f"{repo}/")}
                listing = {f: d for f, d in before.items() if "/repodata/" not in f}
                if (
                    complete
                    and packages == listing
                    and f"{repo}/repodata/repomd.xml" in previous
                    and before.keys() - listing.keys() <= previous.keys()
                ):
                    # the same metadata, rather than a new repomd.xml, which the hosts would download for nothing
                    files |= {f: d for f, d in previous.items() if f.startswith(f"{repo}/repodata/")}
                    unchanged.append(f"{repo}/repodata/repomd.xml")
                    continue
                repodata.write(work / repo, {f.rsplit("/", 1)[1]: listed[f] for f in packages if f in listed})
                if self.signer:
                    self.signer.sign_file(work / repo / "repodata/repomd.xml")
            repomds = {
                repo: (work / repo / "repodata/repomd.xml").read_bytes()
                for repo in repos
                if f"{repo}/repodata/repomd.xml" not in unchanged
            } | self._repomds(latest, {f: previous[f] for f in unchanged})
            for path, text in self._metalinks(latest, repomds, previous).items():
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                (work / path).write_text(text)
            for repo in repos:
                for path in (work / repo / "repodata").glob("*"):
                    files[f"{repo}/repodata/{path.name}"] = sha256_of(path)
                    sources[f"{repo}/repodata/{path.name}"] = path
            olds, written, retired = self._older_keys(
                latest, listed_before, manifest, inputs, [left[f] for f in kept], now, work
            )
            files |= olds
            sources |= written
            for file, text in self._latest_repo_files(manifest, list(olds)).items():
                (work / file).write_text(text)
                files[file], sources[file] = sha256_of(work / file), work / file
            # without its manifest while it changes, see _upload()
            remote.delete(self.storage, [f"{latest}/{trees.MANIFEST}"])
            # all of them, after a publication interrupted, which may have written some already
            changed = {f: sources[f] for f in files if previous.get(f) != files[f] or (f in sources and not complete)}
            self._write(latest, files, changed, on_line, lingering=_metadata(previous))
        self._write_inputs(latest, keys, files, name, {f: left[f].isoformat() for f in sorted(kept)}, retired)

    def _intact(
        self, tree: str, keep: Callable[[set[str]], set[str]], digests: dict[str, str], *, complete: bool
    ) -> set[str]:
        """Return the older versions of the latest snapshot `tree` of a cumulative stage that `keep` keeps, but those an
        interrupted publication replaced, unless `complete`: `keep` is given them to exclude, and others take their
        places.
        """
        kept, checked, replaced = keep(set()), set(), set()
        while found := self._replaced(tree, {f: digests[f] for f in kept - checked}, complete=complete):
            checked |= kept
            replaced |= found
            kept = keep(replaced)
        return kept

    def _replaced(self, tree: str, files: dict[str, str], *, complete: bool) -> set[str]:
        """Return the `files` of `tree` that an interrupted publication replaced by other contents of the same names,
        unless `complete`, telling them: downloaded to check.
        """
        if complete:
            return set()
        with self.project.tmp_dir("replaced") as work, thread_pool(remote.REQUESTS) as pool:

            def replaced(f: str) -> bool:
                return not remote.download(self.storage, f"{tree}/{f}", work / f) or sha256_of(work / f) != files[f]

            found = {f for f, other in zip(files, pool.map(replaced, files), strict=True) if other}
        if found:
            warn(
                f"an interrupted publication replaced {escape(', '.join(sorted(found)))} in {tree}, so they are dropped"
            )
        return found

    def _latest_repo_files(self, manifest: dict[str, str], older_keys: list[str] | None = None) -> dict[str, str]:
        """Return the .repo files of the latest snapshot of repositories: of its own repositories, which follow the
        stage, trusting the keys of its older versions too, `older_keys`.
        """
        platforms = [p for p in self.project.all_platforms() if repo_file(p) in manifest]
        keys = sorted({*_key_files(list(manifest)), *(older_keys or ())})
        return _repo_files(platforms, self.storage, "latest", keys, keep=self.dev)

    def _older_keys(
        self,
        latest: str,
        previous: dict[str, str],
        manifest: dict[str, str],
        inputs: SnapshotInputs,
        left: list[datetime],
        now: datetime,
        work: Path,
    ) -> tuple[dict[str, str], dict[str, Path], dict[str, str]]:
        """Return the public keys of the previous latest snapshot of a cumulative stage that the new one has not, kept
        for its older versions, with their SHA-256, the files written in `work`, and when they left: when `inputs` say,
        or now.

        The key of the signer of the previous snapshot, which the new one replaces, is kept by its fingerprint: from its
        dated snapshot when an interrupted publication replaced it, or the storage lost it. Raise when a key kept is not
        the one of `previous`, before `latest` changes.
        """
        kept: dict[str, str] = {}
        written: dict[str, Path] = {}
        dates: dict[str, str] = {}
        for f in _key_files(list(previous)):
            date = datetime.fromisoformat(inputs.retired[f]) if f in inputs.retired else now
            if not any(d <= date for d in left) or manifest.get(f) == previous[f]:
                continue
            dated = [snapshot_tree(self.project, "repos", inputs.snapshot)] if f == KEY_FILE and inputs.snapshot else []
            if not any(
                remote.download(self.storage, f"{tree}/{f}", work / f) and sha256_of(work / f) == previous[f]
                for tree in [latest, *dated]
            ):
                msg = (
                    "no matching copy of the signing key of the older packages was found at "
                    f"{latest}/{f}{' or in the dated snapshot' * bool(dated)}, so the latest snapshot can't be updated"
                )
                raise BuildError(msg)
            name = signer_key_file(min(key_fingerprints(work / f, work))) if f == KEY_FILE else f
            written[name] = (work / f).rename(work / name)
            if name not in manifest:  # retired again, by its fingerprint and as KEY_FILE: the latest date
                kept[name], dates[name] = previous[f], max(dates.get(name, ""), date.isoformat())
        return kept, {f: path for f, path in written.items() if f in kept}, dates

    def _previous(self, latest: str) -> tuple[dict[str, str], SnapshotInputs, bool]:
        """Return the manifest of the latest snapshot `latest` of a cumulative stage, what it was made from, and whether
        it is complete: otherwise, the manifest of what it was made from. Raise when a manifest no trusted key signs:
        its older versions would be lost.
        """
        inputs = self._read_inputs(latest)
        if manifest := trees.read_manifest(self.storage, latest, trusted=self._trusted):
            return manifest, inputs or SnapshotInputs(keys={}, files={}), True
        if inputs:
            return inputs.files, inputs, False
        for tree in (latest, inputs_tree(latest)):
            if remote.exists(self.storage, f"{tree}/{trees.MANIFEST}"):
                msg = (
                    f"{tree} has a manifest that no trusted key signs, so the older versions of {latest} would be lost"
                )
                raise BuildError(msg)
        return {}, SnapshotInputs(keys={}, files={}), True

    def upload_snapshot(
        self,
        platforms: list[tuple[Project, dict[str, str]]],
        src: Path,
        name: str,
        *,
        stored: dict[str, StoredFile],
    ) -> Callable[[], None]:
        """Upload the repositories of the snapshot in `src` of the `platforms` as `name`, and return what makes them the
        latest ones, see _upload(). The packages the storage has already, in the latest snapshot or the builds, are
        copied there, and so are those of `stored`, not in `src`.
        """
        signed = [f"{BUILDS}/{self.signer.key}/{p.arch}/" for p, _ in platforms if not self.dev and self.signer]
        return self._upload(
            src,
            "repos",
            name,
            inputs={
                p.arch: snapshot_key(p, keys, signer=self.signer, build=self.build, dev=self.dev)
                for p, keys in platforms
            },
            stored=self._built(platforms) | stored,
            dirs=signed,
        )

    def _built(self, platforms: list[tuple[Project, dict[str, str]]]) -> dict[str, StoredFile]:
        """Return the packages of the builds of the `platforms` in the storage, by path in the snapshot, with their
        paths there and SHA-256: of the first architecture, for the source packages.
        """
        stored: dict[str, StoredFile] = {}
        if not (signer := self.signer) or self.dev:  # of other keys, in the snapshot's stored ones then
            return stored
        for platform, keys in platforms:
            repos = {"RPMS": f"{REPO}/{platform.arch}", "SRPMS": f"{REPO}/Source"}
            for package, key in keys.items():
                tree = build_path(platform, package, key, signer.key)
                root, found = trees.read_tree(self.storage, tree, trusted=self._trusted, signer=signer.key)
                # First build wins; within a build the last entry for a basename wins.
                for path, digest in reversed(found.items()):
                    if repo := repos.get(path.partition("/")[0]):
                        stored.setdefault(f"{repo}/{Path(path).name}", StoredFile(f"{root}/{path}", digest))
        return stored

    def upload_isos(
        self, src: Path, name: str, keys: dict[str, str], *, stored: dict[str, StoredFile] | None = None
    ) -> Callable[[], None]:
        """Upload the ISOs of the snapshot in `src` and of `stored` as `name`, with their SHA256SUMS signed by `signer`,
        if any, and return what makes them the latest ones, see _upload(): made from the `keys` of the ISOs.
        """
        isos = src / ISO_DIR
        isos.mkdir(parents=True, exist_ok=True)
        digests = {f: s.digest for f, s in (stored or {}).items() if f.endswith(".iso")}
        digests |= {iso.name: sha256_of(iso) for iso in isos.glob("*.iso")}
        sums = isos / SUMS
        sums.write_text("".join(f"{digest}  {iso}\n" for iso, digest in sorted(digests.items())))
        if self.signer:
            self.signer.sign_file(sums)
        inputs = {}
        for variant, key in keys.items():
            arch, kind = variant.split("/")
            if any(iso.endswith(f"-{arch}{_VARIANTS[kind]}") for iso in digests):
                inputs[variant] = key
        return self._upload(isos, "isos", name, inputs=inputs, stored=stored or {})

    def _upload(
        self,
        src: Path,
        kind: str,
        name: str,
        *,
        inputs: dict[str, str],
        stored: dict[str, StoredFile],
        dirs: list[str] | None = None,
    ) -> Callable[[], None]:
        """Upload the files of `src` as the snapshot `name` of `kind`, and return what makes it the latest one, and
        writes the pages: to call once all the kinds published are uploaded, so that a failure leaves all the latest
        ones as they were.

        The files the storage has, in the latest snapshot or in `stored`, are copied there: from the latest snapshot
        when it has them, which the storage was checked to have, rather than from `stored`, like the builds, which it
        may have lost.
        """
        tree, latest = snapshot_tree(self.project, kind, name), snapshot_tree(self.project, kind, "latest")
        if kind == "repos":
            repomds = {
                repo.parent.parent.relative_to(src).as_posix(): repo.read_bytes()
                for repo in src.glob("*/*/repodata/repomd.xml")
            }
            for path, text in self._metalinks(tree, repomds, {}).items():
                (src / path).write_text(text)
        manifest = _manifest(src, stored)
        previous = self._stored(latest, trees.read_manifest(self.storage, latest, trusted=self._trusted))
        copies = {f: s.path for f, s in stored.items() if manifest.get(f) == s.digest} | {
            f: f"{latest}/{f}" for f, digest in previous.items() if manifest.get(f) == digest
        }
        with activity(f"publishing {tree}", log=True) as on_line:
            self._write(tree, manifest, {f: copies.get(f, src / f) for f in manifest}, on_line)

        def make_latest() -> None:
            with activity(f"making {tree} the latest {kind}", log=True) as on_line:
                self._record_pending(latest)
                if kind == "repos" and (retention := self.project.config.publish.current().retention):
                    self._update_cumulative(tree, name, manifest, inputs, retention, on_line)
                else:
                    self._update_latest(kind, tree, manifest, inputs, on_line)
                on_line("the pages of the directories")
                pages.update_pages(
                    self.project, self.storage, [f"{tree}/", f"{latest}/", f"{inputs_tree(latest)}/", *(dirs or [])]
                )
            console.print(f"[bold green]✓[/] published {tree}, and as {latest}")

        return make_latest

    def _write(
        self,
        tree: str,
        manifest: dict[str, str],
        files: Mapping[str, str | Path | remote.Located],
        on_line: Callable[[str], None],
        lingering: set[str] | None = None,
    ) -> None:
        """Write the `files` to `tree` by batches, then its `manifest`, deleting the files of a failed publication of
        the same name, and of the previous latest snapshot, but the pages and the `lingering` ones: its metadata, which
        a host may read until the next publication.
        """
        for batch in _batches(sorted(files)):
            remote.transfer(self.storage, {f"{tree}/{f}": files[f] for f in batch}, on_line)
        trees.write_manifest(self.storage, tree, manifest, signer=self._signing)
        _delete_stale(self.storage, tree, {*manifest, *(lingering or ()), trees.MANIFEST})


def write_snapshot_files(
    built: list[tuple[Project, dict[str, str]]], dest: Path, storage: Remote, name: str, *, keep: bool
) -> None:
    """Write the contents of the snapshot `dest` of the platforms `built`, see xcraft contents, and the .repo file of
    each platform. The latest snapshot has its own, see Uploader._latest_repo_files().
    """
    published = contents.Published(arches={p.arch: contents.contents(p, keys) for p, keys in built})
    (dest / contents.FILE).write_text(published.model_dump_json())
    keys = _key_files([f.name for f in dest.iterdir()])
    for file, text in _repo_files([p for p, _ in built], storage, name, keys, keep=keep).items():
        (dest / file).write_text(text)
