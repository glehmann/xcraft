"""The release users have: the commit of the latest snapshot of a stage, as its signed inputs record it, which the
maintenance branches start from, and whose builds the main branch adopts, see docs/build-numbering-design.md.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ValidationError

from xcraft.project import INTERNAL
from xcraft.storage import remote, trees

if TYPE_CHECKING:
    from xcraft.project import Project, Remote, StorageName
    from xcraft.signing import Signer

INPUTS = "inputs.json"
"""What the latest snapshot of a stage was made from, a SnapshotInputs, in its inputs_tree()."""


class SnapshotInputs(BaseModel):
    """The input keys of the latest snapshot, by architecture or ISO variant, and its files with their SHA-256: it is
    republished while they are the same.
    """

    keys: dict[str, str]
    files: dict[str, str]
    commit: str | None = None
    """The git commit of its publication, which a maintenance branch of the release starts from: <commit>-dirty for a
    checkout with changes, none for the snapshots published before it was recorded."""
    snapshot: str | None = None
    """The name of the dated snapshot of a cumulative stage, whose latest one has the older versions too."""
    left: dict[str, str] = {}
    """When each older version of the latest snapshot of a cumulative stage left it, by path."""
    retired: dict[str, str] = {}
    """When each public key kept for the older versions of a cumulative stage left it, by path."""
    pending: str | None = None
    """The commit of the publication replacing the snapshot, recorded before it changes what hosts may get: they may
    have it, or a part of it, while the manifest isn't that of `files`, see published()."""


def inputs_tree(latest: str) -> str:
    """Return the tree of what the latest snapshot `latest` was made from, out of it, in the storage."""
    return f"{INTERNAL}/inputs/{latest}"


def published(inputs: SnapshotInputs, manifest: dict[str, str] | None) -> tuple[str | None, bool]:
    """Return the commit of what hosts may get from the latest snapshot whose signed inputs are `inputs`, and trusted
    manifest `manifest`, and whether its publication was interrupted: that of the inputs, or, once the publication
    replacing it may have changed it, which the inputs aren't of, its commit, see SnapshotInputs.pending. An interrupted
    first publication has neither files nor a manifest.
    """
    if inputs.files == manifest and (manifest or not inputs.pending):
        return inputs.commit, False
    return inputs.pending or inputs.commit, True


COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
"""A full commit ID, of SHA-1 or SHA-256: what the inputs of a release record, never a ref, which moves."""


class ReleaseError(RuntimeError):
    """Raised when the commit of a release can't be verified."""


class UnrecordedReleaseError(ReleaseError):
    """Raised for a release published before the commits of snapshots were recorded, whose commit is known otherwise."""


def read_inputs(
    project: Project, storage: Remote, latest: str, *, trusted: Signer | None = None
) -> SnapshotInputs | None:
    """Return the inputs of the snapshot `latest`, or None unless signed by a key of the storage, or `trusted`."""
    with project.tmp_dir("snapshot-inputs") as work:
        if not trees.download_tree(storage, inputs_tree(latest), work / "inputs", trusted=trusted):
            return None
        return SnapshotInputs.model_validate_json((work / "inputs" / INPUTS).read_bytes())


def released_commit(project: Project, source: StorageName, release: str, stage: str) -> str:
    """Return the full commit ID the latest snapshot of `stage` of `release` in the remote storage `source` was
    published from, as its inputs, signed by a key of the storage, record it, for the files of its signed manifest.
    Raise a ReleaseError without inputs signed so, or readable, for a publication interrupted, whose manifest isn't that
    of its inputs, for a commit of a checkout with changes, or anything but a full commit ID; an UnrecordedReleaseError
    without a commit: never an older or unverified one instead.
    """
    try:
        storage = remote.named_storage(project, source, write=False)
    except remote.RemoteError as e:
        raise ReleaseError(str(e)) from None
    latest = f"repos/{release}/{stage}/latest"
    try:
        inputs = read_inputs(project, storage, latest)
    except (FileNotFoundError, ValidationError):
        msg = f"the signed inputs of {latest} are missing or malformed: publish the stage again to write them"
        raise ReleaseError(msg) from None
    if not inputs:
        msg = f"no published snapshot in {latest} has inputs signed by a key of remote.{source}"
        raise ReleaseError(msg)
    # written after the manifest: those of the previous snapshot, the publication interrupted between them
    if not (manifest := trees.read_manifest(storage, latest)) or published(inputs, manifest)[1]:
        pending = f", from {inputs.pending[:12]}," if inputs.pending else ""
        msg = (
            f"the publication of {latest}{pending} was interrupted, so what it was made from isn't recorded: publish "
            "the stage again to complete it"
        )
        raise ReleaseError(msg)
    if not (commit := inputs.commit):
        msg = f"{latest} was published before the commits of snapshots were recorded, so its commit is unknown"
        raise UnrecordedReleaseError(msg)
    if commit.endswith("-dirty"):
        msg = f"{latest} was published from a checkout with changes, {commit}: publish it from a clean checkout"
        raise ReleaseError(msg)
    if not COMMIT.fullmatch(commit):
        msg = f"the signed inputs of {latest} record {commit!r} as its commit, which isn't a full commit ID"
        raise ReleaseError(msg)
    return commit
