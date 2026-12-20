# Design: security fixes under embargo

Status: xcraft implements the private storage, `xcraft branch embargo`, `xcraft push --from private`, the check
of the lift and the storage guard on the public branches below. xcp-ng-dist has `embargo-release.yml`, and its
public repository forbids `embargo/**`. The ruleset of the private repository remains, and must be in place before
xcp-ng-dist takes the xcraft with this guard.

## The problem

A security fix must stay private until disclosure. At disclosure, users need the exact packages tested in
private, even if master has moved on. A rebuild at that point would delay the release and ship untested RPMs.

## Goals

- Start from the release users have and test the fix on hosts with xcp-ng-tests.
- Keep commits, sources, builds, caches and logs private until disclosure.
- Publish the signed builds without rebuilding them. Let master reuse them when their inputs still match.

The [build numbering design](build-numbering-design.md) covers maintenance numbers, concurrent fixes and
merges. This document covers the private repository, testing and disclosure.

## Keeping the embargo private

Use a separate private repository with its own CI runners and secrets. The temporary private forks of GitHub
security advisories run no Actions. Developers follow these rules:

- Work in a clone of the private repository, with the private repository as `origin`, on an `embargo/*` branch
  or a branch of one. Never add the private repository as a remote of a public clone.
- Fetch the public history through a remote that can't push: `git remote add public <url>`, then
  `git remote set-url --push public DISABLED`.
- Never push all branches: no `git push --all`, nor `jj git push --all` or `--tracked`. In a public clone,
  `git.private-commits = "::bookmarks(glob:'embargo/*')"` in the jj configuration of the repository refuses to
  push embargo work.
- Keep discussion, code and logs within the predisclosure agreement: nothing in a public issue, pull request or
  chat, and nothing given to an outside service, AI tools included, unless the agreement allows it.
- Disclose through [the release](#the-release), never by pushing the branch to the public repository by hand.

### Repository rules

The storage guard assumes a clone of one of the two official xcp-ng-dist repositories. Before enabling it,
enforce these rules on GitHub:

- The public repository forbids `embargo/**`.
- The private repository forbids `maint/**` and `stage/**`. Only the deploy key of `master-sync.yml` can update
  master and the numeric version branches there, by fast-forward from the public repository.

This makes the following remote-tracking branches evidence of public history in either clone:
`origin/master`, `origin/<major>.<minor>`, `origin/maint/*` and `origin/stage/<release>/<stage>`. In private,
only the synchronized branches exist. Use these fixed names, never the checkout's `main_branch` setting,
local branches or tags. Keep public refs fetched for private numbering outside `refs/remotes/origin/`.

### Storage guard

1. A checkout declaring `embargo` stays private.
2. If the checkout has no common ancestor with a fetched public main or version branch, its status is unknown.
   The same applies if a shallow boundary hides any history outside the public branches. Check every parent,
   including those of a merge in progress.
3. Ignore commits already reachable from the public branches above. If the remaining history contains a commit
   declaring an embargo or belonging to an `embargo/*` branch, keep the checkout private. Otherwise allow normal
   writes. A local lift alone cannot authorize disclosure.

For private work, refuse `push`, `publish` and `unpublish` to public buckets except for the protected copy at
[release](#the-release). When the status is unknown, allow only removals on public buckets.

The guard cannot recognize a branch forked from an unfetched embargo branch if its history contains no embargo
declaration. Restrict public write credentials accordingly. The guard covers bucket writes. A push to a public
Git repository or fork exposes the commits and potentially the CI logs, whatever the branch name.

### Private storage

The private bucket shares the public buckets' S3 server so disclosure can use server-side copies. It has no
public URL. Commit its configuration in advance and keep the credentials in private CI. xcraft reads and writes
it only in a checkout with embargo work. Elsewhere, like on master, which has the same `xcraft.toml`, xcraft
ignores it, and public CI and developers have no credentials for it.

```toml
[remote.private]
s3_endpoint = "https://s3.example/"
bucket = "xcraft-private"
region = "garage"
trusted_keys = ["<fingerprint of the key of the private CI>"]
```

Private CI signs with its own key. Add the public key to `trusted_keys` of the private and main remotes on
master beforehand. The key reveals nothing about the fix. The copied builds keep their signatures.

In a checkout with embargo work, fetch existing builds, sources, compiler caches and resolutions from public
storage first, then from the private bucket. Upload new sources and builds only to private storage.
`xcraft push --to private` also copies the unchanged builds and sources from main so the test hosts can use the
private set alone.

## The released commit

Start `embargo/xsa-123` with `xcraft branch embargo` in the private clone. Select the stable snapshot, named
`release` in xcp-ng-dist, and the bucket that serves it. Verify the signed inputs and manifest first. The stage
branch can be ahead of the published commit after a failed promotion. Resolve any
[interrupted publication](build-numbering-design.md#advancing-a-stage) before choosing the base. For a legacy
snapshot without a recorded commit, establish its revision before using `--at`.

## Testing in private

Develop on branches of `embargo/xsa-123`. Follow the [concurrent fixes](build-numbering-design.md#concurrent-fixes)
procedure before building final RPMs. Private CI builds the merged fix with `xcraft build --locked` and pushes
the signed builds to the private bucket.

Keep the final RPMs on isolated test hosts until release. Use `xcraft repo <pkg>... --host <host>` without
`--upgrade` to copy a repository over SSH to a test host.
Use `--dependents` to include packages built against the fix. Run xcp-ng-tests against the exact builds intended
for release. Record the tested tip T.

## The release

1. **Recheck T.** Resolve any interrupted publication and verify the signed stable snapshot. If another fix
   shipped since the candidate was prepared, incorporate the published commit, recompute the IDs, rebuild
   and retest in private. Restart at the new T.
2. **Prepare U.** Make a single child of T changing only `embargo = "xsa-123"` to `maintenance = "xsa-123"`.
   Check the [build IDs and keys](build-numbering-design.md#lifting-an-embargo) against T. Reject a merge,
   a different name or any other change.
3. **Copy at disclosure.** Pause competing writes to the public bucket. From T, run
   `xcraft push --from private --to main` for each architecture in the protected release environment. Copy the
   signed builds and sources server-side. Stop if anything is missing or untrusted. Resume writes after the copy.
4. **Publish U.** Push U to the public repository as `maint/xsa-123`. Public CI verifies the lift and fetches
   the copied builds. The release team [moves the stable stage](build-numbering-design.md#advancing-a-stage)
   to U. CI publishes with `--fetch-only` and records U in the signed snapshot. Missing artifacts stop publication.
5. **Cleanup.** [Merge the fix into master](build-numbering-design.md#which-declaration-survives-a-merge).
   Once the signed snapshot confirms U and the release or master keeps it reachable, the team can remove
   the merged maintenance branch and private embargo branch.

## Open questions

- Should the release copy the private compiler caches too?
- Do test hosts need a full snapshot over SSH or direct access to the private bucket?
