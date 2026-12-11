# Design: preview lines

Status: designed, not implemented nor rehearsed yet.

## The problem

A preview gives users a feature before its release, like the support of qcow2, which changed blktap, sm and xapi.
The users who want it install it on their hosts, and keep it for months: the qcow2 preview lived almost a year. Its
packages must keep the fixes of the releases meanwhile, and the hosts must come back to the official packages once the
feature is released, or when they leave the preview.

Previews are frequent, they live long, and they change few packages. Under Koji, the qcow2 preview was a repository of
its own, with blktap, sm and xapi, added on top of the regular repositories. Their releases had a sub-number, like
`1.1.xcpng83` above the release's `1.xcpng83`, with a changelog entry for each change.

## Goals

- The builds of a preview are made by CI, from the head of its branch, signed, kept in the remote storage, and
  published, like those of the releases. They never collide with the builds of the releases, nor with those of another
  preview.
- Only the packages the preview changes, and those built against them, are built for it. The others are the builds of
  the release, which nothing builds again.
- The hosts of a preview install its builds over those of the release, and come back to the official packages with
  a plain upgrade, once the feature is released.
- Several developers work on a preview: each fetches what CI built for it, and builds only their own changes.
- The preview keeps up with the releases, by merges, without rewriting its history.

## Rejected: a dist tag of its own

A preview could be a branch like the version branches, `9.0` while master makes 9.1, numbered against itself, with a
dist tag of its own. But every one of our specs has `%{?dist}` in its Release, so a dist tag changes the release of all
our packages, and their build keys: each preview would build the whole distribution again, and keep a second copy of
it in the storage, for as long as it lives. The upstream packages, only pinned, would not be built, but that is still
too much for frequent previews that change few packages.

## A preview is a line

A preview is a branch, `preview/<name>`, like `preview/qcow2`, which forks from a release and merges the following ones.
Its builds are those of a line: the packages it changes, and those built against them, have builds of its own, with
the suffix of the line; the others have the builds of the release, which it shares.

The branches forked from a preview belong to it, like a maintenance branch to its version: their development builds
are numbered against the preview, and their pull requests target it.

### Releases

A build of a preview has the release:

```
<Release>+b<n>~<name>.<c>
```

- `<Release>` is the one of the spec. A change of the preview adds a level to the Release of the release it last
  merged, see [Changes and changelogs](#changes-and-changelogs).
- `+b<n>` is the next build number of the package in the release, as for a development build: the build the release
  will make of it next. It restarts at 1 when the Release changes, as the build numbers do.
- `~<name>.<c>` is the suffix of the line: its name, and its counter, which goes up at each change of the inputs of
  the build of the package in the preview, and restarts at 1 when `+b<n>` changes.

The tilde puts the build below `+b<n>`, the release's next build, and above `+b<n-1>`, its current one. The counter
orders the builds of the preview between them. Two counters are needed, rather than the build number alone: a preview
numbering its builds with `+b<n>` would use up the numbers of the release, `+b6`, `+b7`, `+b8`, while the release is
still at `+b5`. When the feature lands in master as `+b6`, the hosts of the preview would keep their `+b8~qcow2`, above
it.

The name tells the builds of two previews apart, when both change the same package the same way: the same Release and
numbers otherwise, for different contents, which dnf would never replace, as it would take the installed one as
current. The names are letters, digits and `_`: a `-` is refused in a Release, and `.`, `~` and `^` would cut the name
into parts compared apart.

The development builds take the same form, `~<name>.<c>`, rather than `~<c>.<name>` today, see
[Development builds](#development-builds).

These releases were checked with rpm 4.20, `rpm.vercmp()`, rpmbuild and an upgrade by `rpm -U`, and with libsolv,
which dnf resolves with, by `dnf repoquery --latest-limit 1`. rpm sets no limit on a Release: the bound is the name of
the file of the RPM, 255 bytes, of which a long case, a name of 40 characters and the release of a development build
on a preview, `12.3.4-1+b123~preview_name.45~pr1234.99999.xcpng9.0.x86_64_v2.rpm`, uses 106.

### The counter

The counter of the line is committed, in `xcraft.builds`, a second build ID of the packages the preview builds:
`xcraft build --ids` writes it, a merge numbers it again as it does the build numbers, and `--locked` checks it in CI.
A counter kept in the remote storage would need atomic increments between concurrent runs of CI, and a developer would
have to ask the storage to know a release. Committed, the same commit gives the same releases everywhere, so the same
build keys: CI pushes the builds of the preview with them, and a developer fetches them.

## Changes and changelogs

A change of the preview adds a level to the Release of the release it last merged, then increments it, with a
changelog entry for each change, as for the qcow2 preview: sm at `1` in the release is `1.1`, `1.2`, `1.3` in the
preview; xapi, at `1.1` in the release, as a package following upstream's `1` closely, is `1.1.1`, `1.1.2`.

The release bumps its own last level, the one the preview extends, so its next Release is above all those of the
preview: `1.1.5+b1~qcow2.1` is below `1.2+b1`. The preview may bump a package as often as it needs: the hosts come back
to the release's build once the feature lands there, whatever the number of its changes.

The packages the preview only builds again, like xapi against the changed blktap, keep their Release: only the suffix
of the line tells their builds apart from the release's.

`xcraft bump`, and the bump of `xcraft patchset`, on a preview line, add a level to the Release of the release the
preview last merged, the first time, then increment it. Their notion of a released changelog entry changes the same
way: the latest entry of that release, rather than the one of the fork point, which is the preview for a branch forked
from it.

### Keeping the levels of the preview out of master

A Release of the preview reaching master would put master below the hosts of the preview: from `1.1.1`, master's next
bump would make `1.1.2`, below their `1.1.3`. A sub-number cannot be refused in master, which has those of the
packages following upstream, so the check is on the history: `xcraft preview start` makes the first commit of the
preview, and `--locked` refuses a commit of master which has it as an ancestor, that is, a merge of the preview into
master.

A change of the preview brought to master by a cherry-pick carries the Release of the preview, which nothing tells
apart from a legitimate sub-number. It takes master's own bump instead, `1.1` to `1.2`, rather than the preview's
`1.1.1`: the AGENTS.md and the xcraft skill of xcp-ng-dist say so. A feature usually reaches master by a branch of its
own, with its bump.

## Keeping up with the releases

The preview merges the release tags, `release/...`, never master: its hosts must not get the builds master has not
released yet, tested in no other stage. `master-sync.yml` could make these merges at each release, opening a pull
request when they conflict.

A merge of a release conflicts on:

- `xcraft.builds`, numbered again, as by any merge, with `xcraft build --ids`;
- `xcraft.lock`, locked again;
- the Release and the changelog of the packages that both sides bumped: the release went from `1` to `2`, the preview
  from `1` to `1.3`. The preview adds its level to the release's Release, `2.1`, with a new entry on top for the merge,
  and the entries of both sides below, ordered by their dates, descending, as rpm requires: `1.3` is then listed below
  `2`, which rpm accepts;
- the patches of a package that both sides changed: they are made again from the branch of the preview in the git
  repository of the project, rebased on the release's, by `xcraft patchset`.

The conflicts of the Release and the changelog are mechanical: xcraft could resolve them, leaving only those of the
code and the patches to people.

## Builds and storage

On a commit of the preview branch, every package has the build ID of its line: nothing is a development build. CI
builds the packages of the line, signs them, and pushes them to the remote storage with their keys, which have the
suffix of the line. The packages the preview does not change have the keys of the release's builds, already in the
storage: the push uploads nothing for them.

`push builds` and `fetch builds` decide today from the build IDs: they skip the packages whose build ID is not the
one of the fork point, on the main branch or the maintenance branch of the checkout, and handle the final builds, the
keys without a suffix. On a preview, the fork point is the preview, and the keys of its packages have the suffix of
the line. The development builds, `.dev` and those of pull requests, stay out of the storage, as today.

The compiler caches are kept by line: `push ccache` keeps only the entries of the last build of a package, so a
preview pushing the cache of xapi would replace the release's, which would lose its hits at its next build, and the
other way round. The caches of a preview are in `ccache/<release>/<preview>/`.

A build of the preview fetches its cache, then adds the entries of the release's cache it does not have, as
`fetch ccache` does: the cache of the preview has the objects of its last build, those of its own changes, and the
release's has those of the code the release changed since, which a merge of the release brings to the preview. Only
the entries the two caches do not share are downloaded twice, mostly what changed since the last build of the
preview. Its first build of a package, without a cache of its own yet, starts from the release's alone.

## Development builds

A developer on a preview checks out its branch, or a branch forked from it: with the counter committed, the keys are
CI's, and `xcraft build` fetches its builds, building only the developer's changes. Those are development builds of
the preview, which nest one level below it, by the same rule: the next number of the line, a tilde, a name and a
counter.

| Build | Release |
|---|---|
| master, final | `1+b5` |
| a developer on master | `1+b6~dev.2` |
| preview qcow2 | `1+b6~qcow2.3` |
| a developer on preview qcow2 | `1+b6~qcow2.4~dev.2` |
| a pull request to preview qcow2 | `1+b6~qcow2.4~pr45.812` |

Each sorts above its line's current build and below its line's next one: once the change of the developer is merged
into the preview, CI makes `1+b6~qcow2.4`, which the developer's hosts upgrade to, as they upgrade to master's final
build today.

The development builds take the form `~<name>.<c>`, rather than `~<c>.<name>` today, for the nesting to sort by the
counters of the lines, whatever their names: with today's form, a development build of the preview would be
`1+b6~2.dev`, which sorts above `1+b6~qcow2.4`, rpm sorting a number above letters, so the hosts would keep it after
the merge. The order of today put the counter first so that a host switching from one identifier to another, like from
the builds of one pull request to another's, upgraded the packages that both change. That case is narrow: the packages
only the previous one changed go back to master's build, below it, so the switch takes `dnf distro-sync` anyway.
`xcraft repo --upgrade` should then bring back master's builds of the packages no longer developed, rather than only
upgrade those installed.

## Publication and hosts

CI publishes each commit of the preview to its stage, `preview-<name>`: a whole snapshot, the builds of the preview
and those of the release it last merged, rather than a repository added on top of the release's. A repository on top
would have its builds replaced by the release's next ones, and would run builds made against older libraries than the
release ships.

A host joins the preview with the `.repo` file of its stage, which xcraft makes for each stage, and `dnf distro-sync`.
It leaves it the same way, with the release's: the builds of the preview are above the release's, so leaving before the
feature lands takes a downgrade. Once the feature lands in master, then in a release, the release's builds are above
the preview's: the hosts switching back upgrade with `dnf update`.

When the preview ends, its features are in master, by their own branches; its branch is deleted, and `prune.yml`
removes its stage.

## The changes

In xcraft:

- the preview lines: `preview_branches` in `xcraft.toml`, like `maintenance_branches`, with the fork point and the
  numbering of the branches forked from a preview against it;
- the second build ID of the packages of a line, its counter, numbered, merged and checked like the build numbers;
- the suffix of the line in the release, `~<name>.<c>`, and the nested development builds, `~<name>.<c>` for those too;
- `push builds` and `fetch builds` with the keys of the line; the compiler caches by line, a build of the preview
  fetching the release's too;
- `xcraft bump` and `xcraft patchset` adding a level to the Release on a preview, against the last release it merged;
- `xcraft preview start <name>`, making the branch and its first commit; `--locked` refusing that commit in master;
- the resolution of the conflicts of the Release and the changelog at the merge of a release, maybe;
- `xcraft repo --upgrade` bringing back master's builds of the packages no longer developed.

In xcp-ng-dist:

- `preview/**` in `build.yml`, publishing to the stage of the preview, and in the CI of the pull requests;
- the merges of the release tags into the previews, in `master-sync.yml` or a workflow of their own;
- `prune.yml` removing the stage of a deleted preview;
- the AGENTS.md and the xcraft skill: the bumps of a preview, and a change of the preview brought to master with
  master's bump;
- the procedure of the hosts joining and leaving a preview.

## Open questions

- The key signing the builds of the previews: CI's, or one of their own, which hosts could trust apart from the
  release's.
- The resolution of the conflicts of the Release and the changelog by xcraft, at the merge of a release, or by hand
  at first.
- How often developers build on a preview rather than on a branch of master merged into it: the development builds of
  a preview could come after the rest.
- A helper on the hosts for joining and leaving a preview, or only a documented procedure.
- A preview forking from a version branch, like `9.0`, rather than from master's releases.
