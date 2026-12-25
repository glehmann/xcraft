# Design: preview lines

Status: implemented in xcraft; rehearsed with the splash of plymouth in a first version of the design, whose
changelogs kept the release of master, then tried with a preview bumping as master does, which a sub-number now
replaces; the changes of xcp-ng-dist are to update.

For review: [Build numbers on official branches](build-numbering-design.md) revises the rules below for choosing
the branch and sharing builds. In particular, reverting a feature can require one more preview build so hosts
can upgrade without `distro-sync`.

## The problem

A preview gives users a feature before its release, like the support of qcow2, which changed blktap, sm and xapi.
The users who want it install it on their hosts, and keep it for months: the qcow2 preview lived almost a year. Its
packages must keep the fixes of master meanwhile, and the hosts must come back to the official packages once the
feature is released, or when they leave the preview.

Previews are frequent, they live long, and they change few packages. Under Koji, the qcow2 preview was a repository of
its own, with blktap, sm and xapi, added on top of the regular repositories. Their Release was the one of the official
build followed by `.0.<name>.<N>`, like `10.2.0.qcow2.3` above the official `10.2`, written in the spec, with a
changelog entry for each build. The preview was rebased on each release, like `16.1.0.qcow2.1` on `16.1`, with a single
entry replacing those of the previous builds.

## Goals

- A preview is developed as master is: branches, pull requests, `xcraft bump`, changelog entries and merges, with
  nothing of its own but a sub-number in its releases, and its build numbers.
- The builds of a preview are made by CI, from the head of its branch, signed, kept in the remote storage, and
  published, like those of master. They never collide with the builds of master, nor with those of another preview.
- Only the packages the preview changes, and those built against them, are built for it. The others are the builds of
  master, which nothing builds again.
- The hosts of a preview install its builds, and come back to the official packages whenever they leave it, with
  `dnf distro-sync`.
- Several developers work on a preview: each fetches what CI built for it, and builds only their own changes.
- The preview keeps up with master, by merges, without rewriting its history, and has no build of its own left once
  master has all its changes.

## Rejected: a dist tag of its own

A preview could be a branch like the version branches, `9.0` while master makes 9.1, numbered against itself, with a
dist tag of its own. But every one of our specs has `%{?dist}` in its Release, so a dist tag changes the release of all
our packages, and their build keys: each preview would build the whole distribution again, and keep a second copy of
it in the storage, for as long as it lives. The upstream packages, only pinned, would not be built, but that is still
too much for frequent previews that change few packages.

## Rejected: a preview keeping master's Release

A first version of this design kept the Release of master on the preview: its changes added changelog entries, with
the name of the preview, without bumping. It was rehearsed with the splash of plymouth, and made a preview unlike
master: its changes had to be written again to land on master, with a bump, and once master had the feature, the
preview kept builds of its own, which differed from master's by their changelog only.

## Rejected: a preview bumping as master does

A second version bumped the Release on the preview as on master, `1.1.12` to `1.1.13`. But master bumps to `1.1.13`
too, for other changes: two contents then had the same changelog line, and master's `1.1.13+b1` was above the
preview's `1.1.13+b0.0.qcow2.1`, so the hosts of the preview lost its feature until the preview merged master. The
preview now bumps under master's release, see [Changes and changelogs](#changes-and-changelogs).

## A preview is a line

A preview is a branch, `preview/<name>`, like `preview/qcow2`, which forks from master and merges it. Its builds are
those of a line: the packages it changes, and those built against them, have builds of its own, with the suffix of the
line; the others have the builds of master, which it shares.

The branches forked from a preview belong to it, like a maintenance branch to its version: their development builds are
numbered against the preview, and their pull requests target it. xcraft tells a preview by its `xcraft.toml`, see [The
branch of a preview](#the-branch-of-a-preview).

Following master, rather than its releases, lets a preview take the features developed on master: they depend on what
master has. The hosts of a preview get the builds of master it merged, which no stage has tested yet.

### Releases

A build of a preview has the release:

```
<Release>+b<n>.0.<name>.<c>
```

- `<Release>` is the one of the spec, which the preview bumps under master's, see
  [Changes and changelogs](#changes-and-changelogs).
- `+b<n>` is the current build of master of the same epoch-version-release, as the preview last merged it: `+b5`, or
  `+b5.1` for a maintenance build. A branch of the preview that merged master counts the build of master it merged,
  even under commits of its own. A package whose epoch-version-release master has never built, like one the preview
  bumped, or added, has `+b0`.
- `.0` reserves a level below master's next builds. The maintenance numbers start at `.1`, so `.0` is never one
  of theirs: `+b5.0.qcow2.3` is above `+b5`, and below `+b5.1` and `+b6`. A preview anchored on the maintenance build
  `+b5.1` has `+b5.1.0.qcow2.1`, below `+b5.2`. A release master has never built starts at `+b0.0.qcow2.1`, below
  the maintenance build `+b0.1` and master's `+b1`.
- `.<name>.<c>` is the suffix of the line: its name, and its counter, which goes up at each change of the inputs of
  the build of the package in the preview, and restarts at 1 when the anchor changes. A change of the preview without
  a bump, and a build again against a changed dependency, both increment it, as they did the `<N>` of the Koji
  previews.

A change bumped on the preview, `sm-3.2.12-1.1` while master has `3.2.12-1+b4`, is `3.2.12-1.1+b0.0.qcow2.1`: above
master's current build, and below master's next release, `3.2.12-2`. sm built again against the preview's blktap,
without a bump, is `3.2.12-1+b4.0.qcow2.1`.

The counter orders the builds of the preview between them. Two counters are needed, rather than the build number
alone: a preview numbering its builds with `+b<n>` would use up the numbers of master, `+b6`, `+b7`, `+b8`, while
master is still at `+b5`. When master builds `+b6` with other changes, the hosts of the preview would keep their
`+b8`, above it, and master's `+b6` and the preview's would be two builds of one name.

The final builds of a preview have no tilde. The tilde stays the mark of the development builds, which
`is_dev_build()` tells apart as today. Those of a preview nest below its builds, see
[Development builds](#development-builds).

The name tells the builds of two previews apart, when both change the same package the same way: the same Release and
numbers otherwise, for different contents, which dnf would never replace, as it would take the installed one as current.
The names match `[a-z][a-z0-9]*`, their numbers without leading zeros, which rpm ignores. A `-` is refused in a Release,
and `.`, `~` and `^` would cut the name into parts compared apart. rpm also takes `_` and the other punctuation as
separators, so it compares `foo_1` and `foo1` as equal.

The ordering relies on a dist tag that starts with a letter, like `.xcpng9.0`: rpm sorts the digits of `.0` above the
letters of the dist tag, which puts `+b5.0.qcow2.3.xcpng9.0` above `+b5.xcpng9.0`. rpm 4.20.1 sorts:

```
1+b5.xcpng9.0
  < 1+b5.0.qcow2.3.xcpng9.0
  < 1+b5.0.qcow2.4~2.dev.xcpng9.0
  < 1+b5.0.qcow2.4.xcpng9.0
  < 1+b5.1.xcpng9.0
  < 1+b6.xcpng9.0
```

rpm sets no limit on a Release: the bound is the name of the file of the RPM, 255 bytes. A long case, a name of 40
characters and the release of a development build on a preview,
`12.3.4-1+b123.4.0.previewname.45~99999.pr1234.xcpng9.0.x86_64_v2.rpm`, uses 109 of them.

### The counter

The counter of the line is committed, in `xcraft.builds`, a second build ID of the packages the preview builds:
`xcraft build --ids` writes it, a merge numbers it again as it does the build numbers, and `--locked` checks it in CI.
A counter kept in the remote storage would need atomic increments between concurrent runs of CI, and a developer would
have to ask the storage to know a release. Committed, the same commit gives the same releases everywhere, so the same
build keys: CI pushes the builds of the preview with them, and a developer fetches them.

## Changes and changelogs

A preview is developed as master is. A change bumps the Release with `xcraft bump`, with a changelog entry, and
lands by a pull request to the preview. The first bump of a package on the preview, whose latest changelog entry is
master's, adds a sub-number to master's Release: `1.1.12` becomes `1.1.12.1`. The next bumps increment it, `1.1.12.2`,
as on master. The sub-number goes at the end of the Release, before its macros, like `%{?dist}`, so that rpm sorts it
after master's release and before master's next one, also after a hash, like `2.219ab5b.1`. When master's Release is
still the one of the latest import of upstream, its next one is `3.5.1` after `3.5`: the preview takes `3.5.0.1`,
under it.

Under master's release, a release of the preview is never one of master's: a changelog line names one content only,
and the builds of the preview stay below master's next bump. The build ID, kept out of the spec, tells the builds of
the preview apart between them, and from those of another preview.

A change of the preview lands on master by a branch of its own: the build IDs of a commit are those of its target, so
a branch of the preview's IDs cannot be merged into master, whose `--locked` refuses them, and the other way round.

- A change started from master has its branch merged into master, and a second branch, on top of it, for the preview:
  a merge of the preview numbers it there, with its `xcraft.toml`. Both lines then have the same commits, which bring
  no conflict when master is merged into the preview.
- A change made on the preview is copied to a branch of master, by a cherry-pick or `jj duplicate`, and numbered
  there by `xcraft build --ids`. Its changelog entries come along, with the releases of the preview: the copy takes
  master's next release instead, like `1.1.13` for `1.1.12.1`, with the same items.

A merge of the preview into master would bring its build IDs and its preview setting, which `--locked` refuses out of
a preview.

### The branch of a preview

The history cannot tell a preview: a preview just made is at the tip of master, the checkout of a pull request is a
merge commit on no branch, and a commit not pushed yet is on no remote branch either. Guessing from the bookmarks of
jj, the branches fetched and the variables of CI gave different answers before and after a push, and let a pre-push
check pass that CI then failed.

A preview is told by its `xcraft.toml` instead: `preview = "<name>"`, for the branch `preview/<name>`.
`xcraft branch preview <name>` makes its branch from master with that setting as its first commit, and the branches
of the preview have it too. A merge of master into the preview keeps it, master not having it.

`--locked` checks it against the branch the commit goes to: in GitHub Actions, the target of the pull request,
`GITHUB_BASE_REF`, or the branch pushed, `GITHUB_REF_NAME`; in a pre-push hook of git, the remote branch,
`PRE_COMMIT_REMOTE_BRANCH`; or else the only official branch the checkout is on. It refuses:

- a preview setting on a commit going to another branch, like a merge of the preview into master, or its commits
  copied with their `xcraft.toml`;
- a commit going to a preview without its setting, like a preview made by hand, or a pull request targeting another
  preview.

A commit not on its branch yet, like one about to be pushed, or the merge commit of a pull request, has its build IDs
checked against the tip of the branch it goes to, as CI checks them once pushed.

## Keeping up with master

Master is merged into the preview by hand, with the tools of a merge of master into a branch. Such a merge conflicts
on:

- `xcraft.builds`, numbered again, as by any merge, with `xcraft build --ids`;
- `xcraft.lock`, locked again;
- the Release and the changelog of the packages that both sides bumped. The merge driver of the specs, `xcraft
  merge-spec`, and `xcraft resolve`, take master as the official side and the preview as the branch: the entries of the
  preview move above master's, the newest dated of the merge, under master's new release, like `1.1.13.1` for the
  preview's `1.1.12.2` once master has `1.1.13`. A branch of the preview merging the preview gets the preview's release
  bumped, `1.1.13.2`, as a branch of master merging master. The entries of the preview master has too, with the same
  items under another header, like a change landed by a copy, of another day and release, are master's: when the preview
  has no other entry, the spec takes master's release;
- the patches of a package that both sides changed: they are made again from the branch of the preview in the git
  repository of the project, rebased on master's, by `xcraft patchset`.

Once master has a change of the preview, the merge leaves the spec of its package as master's. Its build key is then
master's, and the preview takes master's build ID: it builds nothing of its own for that package anymore. A preview
whose changes all landed has the builds of master only.

## Builds and storage

On a commit of the preview branch, every package has the build ID of its line: nothing is a development build. CI
builds the packages of the line, signs them, and pushes them to the remote storage with their keys, which have the
suffix of the line. The packages the preview does not change have the keys of master's builds, already in the
storage: the push uploads nothing for them.

`push builds` and `fetch builds` decide today from the build IDs: they skip the packages whose build ID is not the
one of the fork point, on the main branch or the maintenance branch of the checkout, and handle the final builds, the
keys without a suffix. On a preview, the fork point is the preview, and the keys of its packages have the suffix of
the line. That suffix has no tilde, so `is_dev_build()` takes them for final builds. The development builds, `.dev`
and those of pull requests, keep their tilde and stay out of the storage, as today.

The compiler caches are kept by line: `push ccache` keeps only the entries of the last build of a package, so a
preview pushing the cache of xapi would replace master's, which would lose its hits at its next build, and the other
way round. The caches of a preview are in `ccache/<release>/<preview>/`.

A build of the preview fetches master's cache, then its own, whose entries replace master's, as `fetch ccache` does: the
cache of the preview has the objects of its last build, those of its own changes, and master's has those of the code
master changed since, which a merge of master brings to the preview. Only the entries the two caches do not share are
downloaded twice, mostly what changed since the last build of the preview. Its first build of a package, without a cache
of its own yet, starts from master's alone.

## Development builds

A developer on a preview checks out its branch, or a branch forked from it: with the counter committed, the keys are
CI's, and `xcraft build` fetches its builds, building only the developer's changes. Those are development builds of
the preview. They take the next counter of the line, followed by the suffix of today's development builds,
`~<c>.<ident>`, as those of master take the next build number.

| Build | Release |
|---|---|
| master, final | `1+b5` |
| a developer on master | `1+b6~2.dev` |
| preview qcow2 | `1+b5.0.qcow2.3` |
| a developer on preview qcow2 | `1+b5.0.qcow2.4~2.dev` |
| a pull request to preview qcow2 | `1+b5.0.qcow2.4~812.pr45` |
| a pull request to preview qcow2, bumped to 1.1 | `1.1+b0.0.qcow2.1~812.pr45` |

Each sorts above its line's current build and below its line's next one: once the change of the developer is merged
into the preview, CI makes `1+b5.0.qcow2.4`, which the developer's hosts upgrade to, as they upgrade to master's final
build today.

## Publication and hosts

CI publishes each commit of the preview to its stage, `preview-<name>`: a whole snapshot, the builds of the preview
and those of master it last merged, rather than a repository added on top of the release's. A repository on top would
have its builds replaced by master's next ones, and would run builds made against older libraries than master ships.

A host joins the preview with the `.repo` file of its stage, which xcraft makes for each stage, and `dnf distro-sync`.
It leaves it the same way, with the release's: the preview has builds of master not released yet, and its own, above
the release's, so leaving takes downgrades. A change of the preview that never lands stays above the release's builds
too.

When the preview ends, its changes are in master, by their own branches; its branch is deleted, and `prune.yml`
removes its stage.

## The changes

In xcraft:

- the preview lines: the branches `preview/<name>`, which `preview` in `xcraft.toml` declares, with the fork point
  and the numbering of the branches forked from a preview against it;
- the second build ID of the packages of a line, its counter, numbered, merged and checked like the build numbers;
- the suffix of the line in the release, `.0.<name>.<c>`, and the names of the previews checked against
  `branches.PREVIEW_NAME`;
- master's build ID taken by the preview for a package whose build key is master's;
- `xcraft bump` and `xcraft patchset` adding a sub-number to master's release on a preview;
- `push builds` and `fetch builds` with the keys of the line; the compiler caches by line, a build of the preview
  fetching master's too;
- the merge driver of the specs taking the preview as the branch side of a merge of master, under master's release, and
  the side of the preview as the official one of a merge into a branch of it; the entries both sides added with the same
  items taken from the official side;
- `--locked` refusing the build IDs of a preview out of it;
- the preview told by `preview` in `xcraft.toml`, checked against the branch the commit goes to, and
  `xcraft branch preview`.

In xcp-ng-dist:

- `preview/**` in `build.yml`, publishing to the stage of the preview, and in the CI of the pull requests;
- `prune.yml` removing the stage of a deleted preview;
- the AGENTS.md and the xcraft skill: the start of a preview, a branch `preview/<name>` from master, the merges of
  master into it, and the branches landing its changes on master;
- the procedure of the hosts joining and leaving a preview.

## Open questions

- The key signing the builds of the previews: CI's, or one of their own, which hosts could trust apart from the
  release's.
- How often developers build on a preview rather than on a branch of master merged into it: the development builds of
  a preview could come after the rest.
- A helper on the hosts for joining and leaving a preview, or only a documented procedure.
- A merge of master into the previews by CI, opening a pull request when it needs a developer.
- A preview forking from a version branch, like `9.0`, rather than from master.
