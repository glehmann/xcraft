# Design: build numbers on official branches

This proposal revises the numbering rules for [rebuilds](rebuild-release-workflow-design.md),
[previews](preview-design.md) and [security fixes](embargo-design.md). The [build guide](builds.md)
describes current behavior.

- **One pull request proposes one update.** Compute it offline from the destination tip and the final inputs.
  Intermediate commits, development builds and repeated runs of `xcraft build --ids` consume no numbers.
- **Each line remembers the highest number per source package and spec epoch-version-release (EVR).**
  A new EVR starts a counter. A known EVR resumes it. [Restoring a build](#restoring-builds-on-master)
  can lower the active number while preserving the counter.
- **Promotion keeps the tested builds.** Fetch the exact signed RPMs. Never rebuild or renumber them.
- **Only stable forbids downgrades.** Any testing stage can revert a broken update. Check the actual binary
  RPMs against stable at [publication](#advancing-a-stage).

There is no numbering service or global list of binary RPMs. The build cache never supplies the next number.

## Which line am I changing?

Set at most one of these top-level keys in `xcraft.toml`. Master means the project's `main_branch`.

| Command | Official branch | Setting | Starts from |
|---|---|---|---|
| | `master` | none | |
| `xcraft branch preview splash` | `preview/splash` | `preview = "splash"` | master tip |
| `xcraft branch maint 9.0` | `maint/9.0` | `maintenance = "9.0"` | signed stable snapshot |
| `xcraft branch embargo xsa-123` | `embargo/xsa-123` | `embargo = "xsa-123"` | same snapshot, in private |

For the two commands starting from stable in xcp-ng-dist, add `--stage release --from release`.
The setting names the branch. For example, `maintenance = "xsa-123"` names `maint/xsa-123`.
The release comes from `[publish] release`. An embargo selects maintenance numbering and private storage.

Each command commits the declaration and keeps the starting IDs and history. Development branches inherit
the declaration. This works locally even when a Git or jj checkout has no branch name.

### Which declaration survives a merge?

Keep the destination's declaration, including its absence on master. Check it against the trusted target
branch name in the pre-push hook and CI, even after a clean merge.

- To bring a released fix back to master, merge the published commit on a branch of master, remove the
  maintenance setting, run `xcraft build --ids` and open a PR. Keep the merge so master can adopt the builds.
- Merge master into a preview, keeping its preview setting. Bring individual changes back on branches of
  master. Never merge the preview itself into master.

## Which snapshots count?

Start from the destination tip's `xcraft.builds`. For the first update, use the starting commit in the table
above. For a PR, use the target tip of the proposed merge. For push CI, use the tip before the push
(`XCRAFT_PREVIOUS`). A push from A through X to B is one update from A to B. X may have stale IDs.
A fresh clone starts the next update from B, which carries the history even if its build failed.

Only include another line's history and active builds when the update incorporates its relevant tip.

- A preview can take the fetched master tip. Once incorporated, its numbers live in the preview's own file.
  Fetching a newer master changes nothing. If master moves while a merge is under review, merge the current
  tip and recompute to take its builds. Reject an attempt to import builds or anchors from a stale tip.
- Master can take a maintenance build from the current verified signed release commit, even after branch deletion.
  An unreleased fix brought to master gets master numbering.
- A maintenance or embargo branch starts from the signed release commit and incorporates any subsequent
  release before [final testing](#concurrent-fixes).

Check ancestry through all parents, including a merge in progress. A shared topic commit alone supplies
no builds. Fetch the relevant inputs once and use the same revisions for the merge check and its push.

## Choosing a build for each package

### Allocation history

Use the source EVR before the build suffix and dist tag. Group EVRs that RPM compares as equal, such as
versions `1.0` and `1.00` with the same epoch and release. A lower EVR is a valid proposal on master.

The active entry records the current EVR, build number and key. Store the highest number in `previous`
whenever the active entry does not already record it. After A, B and C on master, xen has these entries
(key shortened).

```toml
xen.build = 1
xen.key = "3f1c…e2a0"
xen.evr = "1-3"
xen.previous."1-1" = 5
xen.previous."1-2" = 1
```

| Accepted change | Final RPM before the dist tag | Reason |
|---|---|---|
| A | `1-1+b5` | Fifth build of `1-1` |
| B | `1-2+b1` | First use of `1-2` |
| C | `1-3+b1` | First use of `1-3` |
| One PR reverting C and B with ordinary numbering | `1-1+b6` | Resume after A |
| Corrected update to `1-2` | `1-2+b2` | Resume after B |

Git can restore A's file cleanly. Recompute from C even then. The two reverts leave `1-2` and `1-3` at 1.
Ordinary numbering proposes `1-1+b6` because `previous` contains no key. A developer build can discover
and restore `1-1+b5` from A. Either way, a changed build of `1-2` still gets `+b2`.

Use the same format on every line. Store dotted numbers as strings, for example `"5.3"` or
`"5.3.0.splash.2"`. If a package disappears, keep the maximum for each of its EVRs in `previous`.
Reintroducing it follows the same rule as returning to an earlier EVR.

### Reuse or increment

1. Combine the active and historical numbers of the [applicable snapshots](#which-snapshots-count).
   For each package and EVR keep the greatest full suffix in RPM order, even after a restore.
2. Process dependencies first. For the proposed EVR, keep or adopt an active build at that greatest number
   if its [build key](builds.md#build-keys) matches or it has a valid [reuse](builds.md#reusing-builds)
   for these inputs. Also keep a matching restored build already active on the destination, including
   one inherited at branch creation, unless the merge raises the maximum for that EVR.
3. If no build matches, try a [restore](#restoring-builds-on-master). If nothing can be reused, allocate above the
   maximum. Master increments the first number, maintenance the second and a preview its own counter.
   Missing parts start at zero. Never give one number to two different builds of the same EVR on a line.

| Highest number for this EVR | Master | Maintenance or embargo | Preview splash |
|---|---|---|---|
| None | `+b1` | `+b0.1` | `+b0.0.splash.1` |
| `+b42` | `+b43` | `+b42.1` | `+b42.0.splash.1` |
| `+b42.2` | `+b43` | `+b42.3` | `+b42.2.0.splash.1` |
| `+b42.0.splash.2` | — | — | `+b42.0.splash.3` |

For example, master at `+b42` can adopt a released `+b42.2` if its inputs match. Master already at `+b43`
keeps `+b43` if it matches the merge and builds `+b44` otherwise. No preview supplies builds to master.

A preview appends `.0.<name>.<counter>` to the highest master number it incorporated for the EVR. A revert from
`+b42.0.splash.2` to master's inputs gets `+b42.0.splash.3`, so hosts can upgrade. After merging master's
`+b43`, the preview takes that build if it matches, otherwise it builds `+b43.0.splash.1`. This applies
even if the preview's own inputs stayed unchanged. Retire preview names when deleting their branches.

Use the chosen dependency IDs in the keys of their consumers. Changing only history, branch declarations
or commit IDs leaves build keys unchanged. The cache identifies an artifact by its key and suffix.

### Restoring builds on master

Status: `xcraft reuse --from <rev>`, the explicit restore, is implemented, see
[Restoring builds](builds.md#restoring-builds). The automatic search of the history by `xcraft build` isn't yet.

After reverting one or more changes on a branch of master, run `xcraft build` as usual. Extend automatic
reuse to look for earlier builds before compiling. The proposed `xcraft reuse --from <rev>` selects a
specific revision instead. Both paths use the same checks and record restores in `xcraft.builds`.
Neither needs to recognize a Git revert. A partial revert works too.

For example, reverting an xapi update can restore both xapi and a package built against it, even when
that package kept its spec EVR throughout.

| Package | Before | Broken update | Restore | Next changed build at the restored EVR |
|---|---|---|---|---|
| xapi | `2.9+b5` | `2.10+b1` | `2.9+b5` | `2.9+b6` |
| xcp-featured | `1.1+b7` | `1.1+b8` | `1.1+b7` | `1.1+b9` |

The table shows Releases. Restoring xapi's exact ID lets xcp-featured's key match again. Keep
`xcp-featured.previous."1.2.2-1.1" = 8` alongside its active `build = 7`. Show the old and new IDs in the
build output and the PR. Flag downgrades so testers know to run `dnf distro-sync`.

**Discover candidates.** Initially support new restores on master only. Search the fetched target's
first-parent history for changes to `xcraft.builds`, or read just the named revision on that path.
Consider only whole-number builds of the proposed EVR at or below its recorded maximum. A commit may
never have been built. For matching candidates only, verify the official CI signature, key and suffix
in the main bucket and check availability on every required architecture. Skip unavailable candidates
during discovery.

**Choose a build.** Process dependencies first, computing each consumer's key with the IDs actually chosen.
Apply the [usual auto-reuse exclusions](builds.md#reusing-builds). `--no-reuse` disables discovery.

- If the computed key matches an original build key, take the highest matching eligible number without
  compiling. A restore uses the final RPMs even in a developer build.
- An old `accepts` entry alone proves no equivalence. If there is no exact match, `xcraft build` builds
  normally. Compare the result with the target's build first. If that fails to match, try the highest
  eligible historical build that accepted this key, subject to the same unchanged-source checks. Record
  `reused = "identical"` only after a fresh successful comparison. Otherwise keep the new build.
  `xcraft reuse --from` lists matches through `accepts` for explicit manual approval.

**Verify a recorded restore.** Write the full source commit in `restored_from` on each historical restore.
Keep the marker while the build remains active. Neither `--ids` nor `--locked` searches for a better build.
They validate recorded choices offline using the pinned revisions. Fetch the required history first in
shallow clones. Recheck the inputs after dependency changes and preserve valid restores through merges.
Before merging, CI also verifies the signed artifacts on every required architecture. Keep them through
publication. If a recorded artifact disappears, stop and recompute the proposal without that restore.
Never rebuild a missing RPM under its restored number.

### Choosing the spec Release on a version bump

For each spec updated by `xcraft bump --version`, compare each continuing binary's Epoch and Version before
and after the edit, using RPM ordering. Match by name and compatible architecture. Reject a decrease.
Reset Release to 1 if all advance. If any stays the same, apply the usual release bump to the original
Release. Check that all continuing binary EVRs increased before writing the files.

For example, if lvm2 advances from `2.03.25` to `2.03.26` while device-mapper stays at `1.02.199`, increment
their shared Release from `5.1.3` to `5.1.4`. When both versions advance, reset it to 1. Allocate the build
suffix separately from the resulting source EVR's history.

## Checking a proposal

After resolving the specs, run `xcraft build --ids`. Regenerate the IDs and history from the accepted inputs
even when Git or jj merged the file cleanly. `--locked` computes the same result and compares it with the
checkout. Check the actual merge result before landing. If the target moves, recreate and recheck the merge.
Protect official branches against bypassing this check. Check the transition again on push.

### Exceptional force pushes

Rewrite topic branches freely. Prefer a revert on official branches. Only maintainers may rewrite an official
line, and only unpublished work on master or maintenance. Number the replacement as an ordinary update from
the displaced tip: compute its IDs and history from that tip, as if the replacement descended from it. For
example, if master's highest number for a source EVR is `+b42`, a changed build of that EVR takes `+b43`, never a
higher number. An active build of its key, or a restore of one, keeps its number. A maintenance line numbers
`+b42.<m>` the same way. Regenerate the IDs against the displaced tip with
`XCRAFT_PREVIOUS=<old-tip> xcraft build --ids`. Check them with `xcraft build --ids --check-against <old-tip>`
and in push CI. Stop if the displaced tip is unavailable. The replacement becomes the next baseline.

## Release procedure

### Concurrent fixes

Develop fixes in parallel with distinct development suffixes such as `+b42.1~17.pr123` and `+b42.1~8.pr456`.
One release manager at a time takes one candidate per release through final numbering, building, isolated
testing and publication. Public and embargoed fixes share that procedure.

1. Recheck the signed stable snapshot. If another fix shipped, incorporate it and recompute before building.
   The published build takes precedence over any proposal for the same number.
2. Test the final RPMs **only in isolation** until they ship to stable, as in XCP-ng 8.3. Keep them out of
   shared testing stages. If abandoning the candidate, cancel pending promotions, discard the test
   installations and delete the branch. The next candidate may reuse its number without updating master.
3. Publish those exact RPMs to stable. The signed snapshot names the commit carrying the new numbers.
   If A ships as `+b42.1`, B starts there and uses `+b42.2` for another build of that EVR.
4. Merge the released fix into master. Its builds can now follow the usual testing stages. Delete the
   maintenance branch once the release or master keeps the published commit reachable.

### Lifting an embargo

Follow the [embargo handoff](embargo-design.md#the-release). Check the first public commit U against the
tested private tip T. Its IDs, keys and complete history must match T's. Disclosure spends no new numbers.

### Advancing a stage

In xcp-ng-dist, master selects `incoming`, `preview/splash` selects `preview-splash`, and
`stage/9.0/{ci,testing,release}` selects the corresponding stage for release 9.0. Stage branches keep the
selected commit's declaration and IDs unchanged. Check that `[publish] release` matches the branch.
Publication CI needs only read access to Git.

The signed inputs and manifest identify what hosts can install. If the branch moves to B but publication
fails before B becomes available, the published commit is still A. Follow the [publication and recovery
rules](publishing.md) for a single writer per bucket. Resolve interrupted publication before choosing a base
or discarding a candidate.

Promote with `xcraft publish --locked --fetch-only`. Verify the frozen inputs, keys, suffixes and signed
artifacts without replaying allocation. A missing build stops promotion. If the proposed commit does not
descend from the published one, require explicit acknowledgment after reviewing omitted fixes. A newer
RPM can still lack a security fix. All other checks still apply.

- Allow withdrawals on `incoming`, `ci`, `testing` and previews. Remove withdrawn higher versions from the
  active repository even when it retains older versions. Ask testers to run `dnf distro-sync`.
- Set `withdrawals = false` on `release` alone. Reject a candidate that loses or lowers any published
  maximum, including for removed packages, even on a divergent promotion. Under exclusive access, compare
  actual binary RPMs against the latest verified stable snapshot by name and compatible architecture.
  Reject a lower full EVR, including build suffix and dist tag. An equal EVR must identify the same build.

Ordinary PRs need no stable lookup. A build accepted on master can fail promotion. Fix the packaging in a
new candidate and retest. The stable check covers the destination snapshot. It cannot detect every past use
of a binary EVR after a subpackage disappears or moves to another source.

## Migration

For the proof of concept, seed each line from its current `xcraft.builds`, including recorded removals.
Keep those IDs unchanged. An older EVR absent from the starting file can reuse a pre-switch number.
We accept that limitation and skip historical reconstruction.

Update all readers, writers, conflict resolution and `--locked` together. Update the xcraft pin and CI,
replace the branch patterns with declarations and replace release tags with verified release commits in
numbering and publication. Apply the [embargo repository rules](embargo-design.md#repository-rules) before
switching the storage guard to the public branch names.

## Rehearse the switch

Extend the tests for [numbering](../tests/test_buildid.py), [publication](../tests/test_publish.py) and
[storage](../tests/test_remote.py).

- Revert twice in one PR, with and without recomputing between reverts. Reject missing history even
  after a clean merge. Remove and restore a package last released at `+b42.2`. Expect `+b42.3` on maintenance.
- Restore xapi and xcp-featured automatically and with `--from`. Expect the same IDs. Keep them on an
  unrelated update. Change the consumer and expect `+b9`. Check `--no-reuse` and a stale `accepts`.
- Hide one architecture of xapi before discovery. Expect new builds of both packages. Hide only
  xcp-featured's and restore xapi alone. Losing either artifact after selection must fail verification.
- Fast-forward through a shared topic commit. Check a fresh clone and a preview merging master. Verify
  an official rewrite preserves all numbers and cannot change a build under the same ID.
- Abandon an isolated candidate, reuse its number, release the replacement and delete its branch. Start
  the next fix from the signed snapshot. Rehearse disclosure with a public fix waiting its turn.
- Bump lvm2 with and without a device-mapper version increase. Reject a binary version decrease.
- Withdraw a broken update from testing with retention. Refuse it on stable. Interrupt a promotion and
  verify the published base. Check a reviewed divergent promotion still fails on missing builds or history.
