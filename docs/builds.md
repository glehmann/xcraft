# Builds

The keys of the builds, their numbers, the reuse of builds, and the development builds.

## Build keys

Each build of a package has a **key**: a SHA-256 of everything that goes into it, the same on all the architectures.
xcraft never builds a package whose build with the same key and release suffix it already has, locally or in the
[remote storage](remote-storage.md), unless `--fetch=none`; it builds it again as soon as one of its inputs changes. A
build is named by its key and release suffix, `%{autorev}`: the number of its [build ID](#build-ids), `+b<n>`, and
its development build suffix, if any, in `.xcraft/cache/builds/<fingerprint>/<arch>/<pkg>/<key>+b<n>/`, and in the storage,
`.xcraft/builds/<fingerprint>/<arch>/<pkg>/<key>+b<n>/`, by the key signing it. A [development build](#development-builds), or one built against development builds,
is named by the hash of its key and of the names of the builds of ours it is built against instead, with its suffix.

**What it covers.** The key of a package is made of:

| Part | What it is | Changed by |
|---|---|---|
| The recipe | The Containerfile of the image, the build script, `xcraft/buildenv/scripts/build.sh`, the `.repo` file of the local repository, and the scripts recording what the builds install and isolating them from the network | A change to how xcraft builds, but one declared making the same packages |
| The build environment | The base image, pinned by digest, `packages` of `xcraft.toml`, the repositories, the RPM macros (`%dist`...), the `release_suffixes`, and the names and URLs of `extra_upstream` | Any change to these settings |
| The image | The upstream binary packages of the build environment image of all the architectures, by their pins in the lock: version, architecture and SHA-256 (see [The lock](dependencies.md#the-lock)) | An update of a package of the image, or other contents pinned for it |
| The package | Its name, and all the files of `<repo>/<pkg>/`, but `origin`: their paths, contents, and whether they are executable. The `sources` manifest covers the archives by their SHA-256 | Any change to the spec, a patch, a source file, or an archive |
| Its build root | The upstream binary packages of its build root besides the image's, on all the architectures, by their pins, and what it is resolved from besides its `BuildRequires`: its dynamic `BuildRequires`, and what rpm generated for the binary packages of ours it may have, as `xcraft.builds` records them | `xcraft lock --update` of one of them, a change of its `BuildRequires`, or what the builds found |
| Its dependencies | The build IDs, numbers and keys, of the packages of ours its build installs (see [Dependencies](dependencies.md)), like `kernel-headers`, or `xcp-ng-release`, which obsoletes almalinux-release, in all the build roots | Any change to one of them, recursively |

The first three are common to all the packages: changing one of them rebuilds everything. Packages depending on each
other, a cycle, share the hash of them all, from which each one gets its own key.

**What it does not cover.** The architecture, which is the directory of the builds; the path of the checkout, the
machine, the user and the time; `origin`, and the files out of `<repo>/<pkg>/`, but those above; the upstream
packages of the source packages `xcraft reuse --built-against` ignores the updates of, but their names and architectures. So the
same commit gives the same keys everywhere, on all the architectures: a build pushed by CI, or by a colleague, is
fetched by any checkout instead of being built again.
The local repository of the builds gets its own name in each checkout, `xcraft-<project id>`, for its own metadata in
the dnf cache the containers share, but the recipe the key covers has a placeholder instead.

**What a change rebuilds.**

- A spec or a patch: the package, and those built against it, directly or not (`xcraft graph --dependents <pkg>`);
- a version or a release bump: the same, as it changes the spec;
- an update of the lock: the packages with the updated package in their build root, and those built against them, or
  everything when the package is in the image, on all the architectures, even when only one has it;
- the configuration of the build environment, or a new version of xcraft changing the recipe: everything.

**Same builds.** A change to the recipe which makes the same packages, like a fix of how it fails, can keep the
builds: `_SAME_BUILDS` of `xcraft/builds/buildkey.py` maps its hash to the one of the earliest recipe making the same
packages, which stays in the keys.
Not the packages, nor the image: what a package directory has goes in its source RPM, and what the image has can change
the builds. `should_map_earlier_recipes_making_the_same_builds` fails on a change to the recipe in the keys, giving the
new hash, to choose between both.

`xcraft build --dry-run` shows what would be built or fetched, with how many packages are cached, before building
anything. The builds only show the packages they build or fetch, with how many are cached.

**The build root is resolved.** The key is known before building, on every architecture: it covers the build root
dnf resolves from the `BuildRequires` and the lock, without building. When a build finds what changes the build roots,
like a new requirement rpm generated, `xcraft.builds` gets it, and the builds are cached under the keys computed with
it, which the next commands find. With `--locked`, for CI, such a build fails instead, as its key would not be the one
of the committed locks.

## Build IDs

Each package has a build ID, in `xcraft.builds`, to commit: a number and the key of its build, its `build` and `key`
lines, like `xen.build = 42` and `xen.key = "3f1c…e2a0"`. The number is in the releases of its builds, as `+b<n>` in `%{autorev}`, at the start of `%{dist}`:
`1+b42.xcpng8.99` for `Release: 1%{?dist}`. Every package must end its release with `%{?dist}`, or with
`%{?autorev}` for the package defining `%{dist}`. `xcraft build`, `repo` and `publish` update the build IDs, before
building, and after, with what the builds found.

The build IDs are numbered from the accepted commit of the line, never from the checkout's `xcraft.builds`. That
commit is the tip of the branch a pull request goes to, or the branch before a push, `$XCRAFT_PREVIOUS`, or the
branch a `pre-push` hook pushes to, as fetched. Otherwise, it is the latest commit of the line's first-parent chain
that the checkout has, like the tip of the main branch, `main_branch` of `xcraft.toml`, `master` by default, where the
current branch forks from it. The commits of a topic branch, even merged by the line, count for nothing. A tip of the
line keeps its own build IDs, whose keys `--locked` still checks: only a pull request, a push, or a `pre-push` hook
checks the change from the commit before. A build with no commit before, like a scheduled one, keeps the build IDs
of the tip. A new branch pushed, which CI tells by `$XCRAFT_PREVIOUS` of zeros, is numbered from the commit its line starts
from: the parent of the first commit declaring the line, which `xcraft branch` makes, or which lifts an embargo. A
new maintenance or embargo branch of a project with `[publish.stable]` is numbered from the release. A new preview
starts from the tip of master. A pull request fails when the checkout doesn't descend from that
commit, and a push that doesn't descend from it rewrites the branch, see below. Both fail when CI didn't fetch that
commit, or when its `xcraft.builds` can't be read. `$XCRAFT_PREVIOUS` only counts for a push
to a branch of the line, and a push to a topic branch needs no main branch fetched.

For each package and epoch-version-release, without `%{dist}`, the line remembers the highest number it gave. The
build ID has the current one, as `xen.evr = "4.17.5-1"`, and its number. The history of `xcraft.builds` has the
others, and the highest number of the current one when the build ID has a lower one:

```toml
xen.build = 1
xen.key = "3f1c…e2a0"
xen.evr = "4.17.5-2"
xen.previous."4.17.5-1" = 5
```

A package keeps the build ID it has at the highest number of its epoch-version-release, as long as its key is the same,
or a reuse accepts its key, see [Reusing builds](#reusing-builds). Otherwise it gets the next number after that highest
one, or 1 for an epoch-version-release the line never built, like after `xcraft bump`: its RPMs tell the builds of each
one apart already. A lower one is fine: a revert to an older release resumes after the highest number it had, and a
package removed then brought back resumes after its last number too, which the history keeps. rpm compares some
epoch-version-releases as equal, like `1.0-1` and `1.00-1`: they share their numbers. The history has no keys, so a
build is never taken back from it. Without its `evr` line, which the build IDs given before it lack, a build ID counts
as of the current epoch-version-release: `xcraft build --ids` adds those lines, to commit.

So a branch keeps the same numbers however many times it changes the package, and however often they are computed, and
once its line gave those numbers to other builds, computing the build IDs again gives the next ones, even while a merge
is in progress. The packages built against it get new numbers too. The reason of a new number is in the same commit: a
change of the package, of the lock, or of another build ID; or a reuse. Out of a git repository, or without the main
branch, there is nothing to number against: the numbers stay those of the working tree, 1 for new packages. The
packages in a merge conflict of `xcraft.builds`, git's or jj's, get their lines written again, which the update of the
build IDs names; with git, `git add xcraft.builds` then marks the conflict resolved. Those left with nothing recorded by
their builds get what the builds of the main branch recorded, which those they keep or reuse have, and those built again
replace.

The builds update the build IDs first; `xcraft build --ids` only updates them, without building, like after changing a
package or resolving a merge conflict, to commit them; `xcraft status` shows them without writing them. The update
warns of a package whose changelog changed since the main branch, but not its release, like after a rebase on a main
branch which bumped it too: its builds would have the release of those of the main branch, for other changes.

`xcraft build --ids` fails when a spec can't be parsed, as the release of its package is unknown, and shows the error of
rpm. It happens after a merge without conflicts, when both sides added a patch of the same number. The builds only warn
of it, to still build the other packages.

With `--locked`, the builds fail instead of changing the build IDs or their history, which it computes again from the
accepted commit, even when git merged `xcraft.builds` cleanly, like a revert restoring an older one. So a merge
conflict resolved by keeping one side, a rebase keeping a stale `xcraft.builds`, or an edited history fail, and
`xcraft build --ids` fixes them, to commit, and `xcraft status` names them, in its hint. CI needs the commit it numbers
from: the target of a pull request, or for a push, the branch before it, with the history since. A push of several
commits is one update: the numbers of the commits in between, never built, are given again.

Rewriting an official branch is an exception: prefer a revert. Only the maintainers rewrite one, and only work that was
never published, on the main branch or a maintenance one. The maintainers make sure the work was never published,
and branch protection limits who may rewrite: xcraft doesn't scan the history for that. A rewrite still reads the
release where any push would, see [Maintenance branches](#maintenance-branches). A topic branch is rewritten freely.

A rewrite is numbered as any push, from the tip it replaces: its build IDs and their history are those it would have
if it descended from that tip. So a build of the tip keeps its number while it has its key, and so does a restore of
one. A changed build takes the next number: on master, `+b43` when the highest number of its source
epoch-version-release is `+b42`, never a higher one; on a maintenance branch, the next `+b<n>.<m>`. Before a force push,
`XCRAFT_PREVIOUS=origin/<branch> xcraft build --ids` numbers the checkout after the tip it replaces, and
`xcraft build --ids --check-against origin/<branch>` checks its build IDs, without changing them, as `--locked` after a
push from that tip. CI does the same for a push that doesn't descend from `$XCRAFT_PREVIOUS`, and so does the
`pre-push` hook against the branch as last fetched. Once pushed, the rewrite is the commit the next builds are
numbered from, as any tip.

The rewrite fails when the tip replaced isn't fetched, or has no `xcraft.builds`, which can't tell the numbers it gave.
It fails too when that tip declares another line or another main branch, or shares no history with the checkout. It
refuses to rewrite a preview, whose builds are above others', and an embargo branch, whose builds were tested in
private.

## Merging the specs

A branch bumping a package that its official line, like master, bumped too conflicts with it on the `Release:` of the
spec and on the top of its changelog, where both added an entry. xcraft resolves these conflicts the same way each
time: the official line keeps its release, and the branch takes the one after it, its release bumped, with its newest
entry of that release, of the day of the merge, first, as it lands after the official line. The other entries are
merged by date, as rpm requires, and the rest of the spec by `git merge-file`, which leaves the real conflicts, like
those of `%prep` or the patches, marked, ours first. A branch that changed the version, in `Version:` or in a macro of
it, as its newest entry tells when it names a version, keeps its release, reset by the update. Entries of the same author and day are told
apart by their text, there and in finding the official side. A `Release:` that both sides changed without both adding an entry is left marked.

The official side is the one whose latest changelog entry is in the same spec of the main branch or of a maintenance
branch: theirs when master is merged into a branch, ours when a branch is merged into master or
rebased on it.

- `xcraft merge-spec BASE OURS THEIRS [-o OUTPUT] [--path PATH]` merges a spec, at `PATH` in the repository. It is
  the merge driver of git for the files of `merge=xcraft` in `.gitattributes`, like `*.spec merge=xcraft`, for the
  merges, rebases and cherry-picks: xcraft configures it in the clone, which git requires, at its first command
  preparing the project, like a build. For jj, it is a merge tool, in its configuration:

  ```toml
  [merge-tools.xcraft]
  program = "/path/to/xcp-ng-dist/.venv/bin/xcraft"
  merge-args = ["merge-spec", "--path", "$path", "$base", "$left", "$right", "-o", "$output"]
  merge-tool-edits-conflict-markers = true
  merge-conflict-exit-codes = [1]  # the conflicts left, marked
  ```

  for `jj resolve --tool xcraft <spec>`, which resolves the conflicts of any revision, without its checkout.
- `xcraft resolve [<pkg>...]` resolves the conflicts already in the checkout: from the versions of git's index, which it
  then marks resolved, or else from the conflicts marked in the specs, with their base, like git's diff3
  style or any of jj's. Without packages, it writes `xcraft.lock` without its conflicts too, see
  [Merge conflicts](lock-design.md#merge-conflicts).

The conflicts of the locks don't stop the commands: they read `xcraft.lock` as the merge of the sides of its
conflicts, and write it without them, and they number the packages of the conflicts of `xcraft.builds` again.
`--locked` refuses both, for CI.

## Reusing builds

Rebuilding with a new number is the default. A maintainer can instead reuse the build of the main branch, where the
current branch forks from it, despite changes, with the reason in the commit:

- `xcraft reuse <package>...` reuses the builds of the given packages, whatever changed but their own directories,
  like the packages of ours they are built against;
- `xcraft reuse --built-against <upstream>...` reuses the builds of the packages whose only changes since the main branch
  are updates of the given upstream packages, binary or source names, like an ABI compatible security fix: their
  directories, `xcraft.toml` and the build IDs of our packages they are built against are those of the main branch, and
  so is what the lock has for them, but the versions of these packages;
- `xcraft reuse --built-against <package>...` does the same for packages of ours, by package or binary name: it reuses the
  builds of the packages whose only changes are that they are built against these, changed, like a fix of xen leaving
  its interfaces as they are, which would rebuild blktap, qemu or xapi otherwise. The given packages are built again.
  The packages built against them are not reused when their build environment changed too, like with an upstream
  package that a given one requires now: `xcraft reuse` warns of each package it does not reuse, with why, and hints at
  naming them, to reuse their builds anyway.

The build ID then has the number and the key of the reused build, and the key it accepts, an equivalence chosen by the
maintainer, in its `accepts` line, with `reused = "manual"`, rather than `"identical"` for a build made again the same,
see below. It holds while the key is the accepted one: another change gives another key, and the package a new number,
as usual. When its own directory did not change, like after another change of a package it is built against, the new
number comes with a hint at `xcraft reuse`, which keeps the build when the change doesn't need a rebuild either. The
packages built against a reused one have its reused key in theirs, so they keep their builds too, unless they changed
otherwise. A reused build is never made again: it is the one of the main branch, cached, or in the remote storage, on
each architecture: `xcraft reuse` warns when it is neither for an architecture the spec does not exclude, where it would
fail to build, like a newly added one. Change the release of the package instead. Reusing builds needs the main branch,
in a git repository.

The builds reuse a build of the main branch by themselves when they make it again: a package given another build ID, but
with the same directory as there, like after a change of a package it is built against, is built, then compared to the
build of the main branch, cached or fetched from the remote storage, in the image of the host. When they are the same,
it reuses it, as `xcraft reuse` would, and its new build is dropped: those built against it keep theirs too, unless they
changed otherwise. A reuse accepted with the new build ends, as its release is another: the package is built and
compared. The same, for two builds, is the same packages, with the same files, by their paths, digests, modes, owners,
groups, flags, link targets, languages and what `rpm -V` verifies of them, not their times, and the same groups of hard
links, the same dependencies, with the release of the build replaced in those
on its own packages, but the requirements rpm adds for a `~` or a `^` in a release, and the same scriptlets and
triggers, with the release replaced in the name-version-releases of its packages and in the triggers on them, see
`buildenv/scripts/same.py`: a build environment and specs making the same files whatever the release, like
xcp-ng-dist's, see [identical-rebuilds-design.md](identical-rebuilds-design.md). The architecture of the build decides
for all of them, as the build ID is the same on all: the others then take the build of the main branch, without
comparing. With `--locked`, like in CI, the builds never reuse, as it would change the build IDs: the developer's builds
do, to commit. Nor do the builds of a package linked to a source tree, or built against one: the build IDs are those
of the packages as committed. With `--no-reuse`, they do not either: the rebuilds keep their own build IDs, like when
the main branch
lacks the builds of an architecture, being added, which would otherwise have nothing to take. That is not the norm,
where all the packages build on all the architectures: a missing build is then a failure to fix.

A package with its release in its files, like a kernel, whose `uname -r` has it, is never made the same with another
build number. `release_in_files = ["kernel"]`, in `xcraft.toml`, lists them. When such a package may reuse the build of
the main branch, it is built with its build number first, and compared. When it is not the same, it is built again, with
its own number: twice then, but once for the same inputs, as xcraft notes the difference in `.xcraft/differing/`. It is
built once, with its own number, whenever the builds don't compare: when its directory changed, or it is linked to a
source tree, and with `--locked`, `--no-reuse` or `--nocheck`.

## Restoring builds

After a revert on a branch of master, the packages get new numbers by default, even when their sources are those of an
older build. `xcraft reuse --from <rev>` restores the older builds instead, from the commit of `<rev>`:

```sh
git revert <the broken update>
xcraft reuse --from <a commit of master before it>
```

- The commit must be on the first-parent line of master, as the checkout has it. A shallow clone needs its history:
  `git fetch --unshallow`.
- Only a build of master with a whole number, `+b<n>`, is restored. Its epoch-version-release must be that of the
  spec, and its number at most the highest one of that epoch-version-release.
- By default xcraft considers all packages. Naming packages limits the selection. It processes dependencies first,
  so restoring a dependency can make a consumer's key match again.
- The original build key must match the current inputs. An `accepts` entry alone never qualifies a build, even
  when its package is named. A restore clears the old `accepts` and `reused` fields.
- The main remote storage must have each restored build, whole and signed by a key it trusts, on every architecture
  its spec builds it for. Otherwise the build isn't restored, and the packages built against it aren't either. The
  local caches and the development builds don't count.
- Packages linked to their source trees can't be restored.
- Only the branches of master restore builds. The previews and the maintenance branches don't, but a preview merging
  master keeps the builds master restored.

The build ID then has the number and the key of the old build, and `restored_from`, the full commit it comes from. The
history keeps the highest number of the epoch-version-release, so the next change of the package takes the number after
it: a package at `+b8` restored to `+b7` gets `+b9` next. xcraft shows the build IDs it replaces. A build going lower
than master's needs testers to run `dnf distro-sync`, which the pull request says. A restored build is final, even in
a development build, and is never built again: without it in the cache or the remote storage, the build fails.

The next commands check a restore, offline, against the commit it names. The build must be that commit's, with the same
number, key and epoch-version-release. A restore the checkout adds must be made from the current key, and accept no
other one. A restore master accepted may be reused later, like any build of master. The commit must be on the
first-parent line of the checkout's line, so a shallow clone needs the history down to it. The restores master accepted,
and those the maintenance branches and the previews inherit, are checked too: the commands fail when they can't be
verified. `xcraft build --ids` drops a restore of the checkout that is no longer valid, with a warning, and `--locked`
fails. A promotion, and a rewrite of a branch, check them as well. A rewrite never drops the commit a kept build
restores, nor changes it. A restore stays through merges while the key is the same. A merge conflict on the package in
`xcraft.builds` drops it: run `xcraft reuse --from` again.

Before merging, CI runs `xcraft reuse --check`. It checks the build IDs as `--locked` does. It also fails when the
main remote storage lost a restored build, or has it unsigned by a key it trusts. Without a restore, it needs no remote
storage. As a restored build is never built again, put it back in the storage, or change the package, like its
release, which gives it a new build. `xcraft reuse --from` fails the same way on a restore that master accepted. On a
build it would restore, it warns instead, and restores neither it nor the packages built against it.

`xcraft reuse --from` reads only the commit given. Searching the history of master for builds to restore, by
`xcraft build` itself, isn't implemented yet: see [the design](build-numbering-design.md#restoring-builds-on-master).

## Reproducible builds

`xcraft reproduce` builds packages again, all by default, and checks that they are the same as their builds, which
must be ready: built, or in the remote storage, which they are fetched from, with those of what they need. It never
builds them first, which would only make the build to compare with: it fails instead, see `xcraft build`, so that a
check costs one build of each package. Each one is built again alone, with the same key and release,
against the same builds of the packages it is built against, without its compiler caches, ccache's and dune's, nor
anything fetched, then compared with its build as the reuses of the rebuilds compare them, see
`buildenv/scripts/same.py`. `--with-caches` keeps the compiler caches, for a quick check of the rest, like the links and
the packaging: what they cache is the same by construction, copied from them, the compilations whose determinism a cache
relies on. Its build stays; the rebuild is dropped, or kept in `.xcraft/reproduce/<package>/again` when it differs,
which fails. `--times <n>` builds each package again that many times, until a rebuild differs: some differences come
only sometimes, like those of an order of the files of a directory, or of threads. On the builder of the architecture,
if any, unless `--local`, like `xcraft build`. What makes builds differ, and how xcp-ng-dist's are made the same, is
in [identical-rebuilds-design.md](identical-rebuilds-design.md).

## Maintenance branches

A fix of a release, like a security fix under embargo, is made on a maintenance branch, `maint/<name>`, or
`embargo/<name>` under embargo: from the commit of the release, while master went on. Its `xcraft.toml` declares it,
`maintenance = "<name>"` or `embargo = "<name>"`, which its branches have too, and which tells the line of their builds
rather than the names of the branches. Its builds are final ones, numbered `+b<n>.<m>`: the number of the release's
build, `n`, and a counter of the builds of the branch, `m`, from 1: `1+b42.1.xcpng8.99` upgrades the release's `1+b42`,
and master's next build, `1+b43`, upgrades it. A greater epoch-version-release gives `+b0.1`. The branches of a
maintenance branch get development builds of these numbers, `+b42.3~1.dev`.

`xcraft branch maint [<name>]` makes `maint/<name>`, the release of `[publish]` by default, `--release` for another
one, at the commit of the latest snapshot of the stable stage of the release, `--stage` for another one, in its
remote storage, `--from` for another one, or at that of `--at`, with a first commit declaring it. The stable stage and
its storage are those of `[publish.stable]`, or else `stable` in the main storage. Its signed inputs tell the commit.
`--at` is for a release published before they recorded it: it only starts the branch, and proves no release. A snapshot of the release of another fix declares that fix's branch, which the first commit replaces.
`xcraft branch embargo <name>`, with the same options, makes an embargo branch the same way, like `embargo/xsa-123`.
The branch of the line must be fetched to number its builds. A commit is a maintenance branch's when it is on its
first-parent chain, but not on master's: so the maintenance branches must be merged into master with merge commits,
not fast-forwarded nor squashed. The merge into master removes the declaration, which `--locked` refuses on a commit
going to master.

The release users have is the latest snapshot of the stable stage, which `[publish.stable]` names, with the remote
storage of its snapshots. That stage never withdraws packages, `withdrawals = false`. Its inputs, signed by a key the
storage trusts, tell the full commit ID of the release, for the files of its signed manifest. xcraft reads the release
once for the command, only when a commit brings work of another line, which `xcraft.toml` tells offline:

- on master, commits declaring a maintenance or embargo line, even after the branch was deleted;
- on a maintenance or embargo branch, commits that don't descend from the commit declaring its line, like those of
  master, of another fix, or of an older branch of the same name.

When the commit merges the commit of the release, newly, through any parent, a merge in progress too, it adopts the
builds and the history of the release, as a preview does master's:

- the builds of the release whose keys match are adopted, like `+b42.1` on master at `+b42`, or `+b43` on a
  maintenance branch merging master released;
- a higher number master or the line already has wins, and a package changed gets the next number after both;
- the history of the release, of its removed packages too, joins the line's;
- a number the release and the line both give to different builds of the same epoch-version-release is the release's
  build: a fix concurrent with a released one, merging it before its final tests, numbers after it.

So master merges a released fix by a branch of master merging the commit of the release, and numbers the work of the
maintenance branch after it as its own. A maintenance or embargo branch merges the release the same way. The release is
read again by the check of the pull request and by that of the push: a newer release between them, whose commit the
merge doesn't have, changes the build IDs, and fails the push.

A push to a maintenance or embargo branch, whose builds are final ones, reads the release too. A new branch must start
from its commit, as `xcraft branch` does, even under the name of the deleted branch the release was made from: merging
the release isn't enough. An existing one must have merged it, before the final tests of its builds. A rewrite of an
existing branch must have merged it too, and is numbered as a push merging it. The lift of an embargo is exempt: it keeps the builds tested in private.

The ordinary pull requests and commits, the previews, and the projects without `[publish.stable]` never read the
release, offline. The commits merging another line read it, those of a pull request, and those `--check-against` checks, too. A push
to a maintenance or embargo branch reads it, even when it rewrites the branch.

The settings telling what the release is are those of a commit already accepted. For an existing branch, it is the tip
before the push, or the tip replaced. For a new branch, it is the tip of master, or of the branch `$XCRAFT_MAIN_BRANCH`
names, which CI or the `pre-push` hook set for a project whose main branch is another one: origin's as fetched, or else
the local one. The checkout never chooses it. The `xcraft.toml` of that branch, and the checkout's, must name it as the
main branch. The push of a new maintenance or embargo branch fails when that branch isn't fetched, so CI fetches it. The settings
are `[publish.stable]`, the release, and the remote storage of the stable stage, with its trusted keys. A commit
reading the release that changes them fails: they change in a commit of their own. A release that can't be verified fails the command too: unsigned
inputs, missing or malformed ones, an interrupted publication, whose manifest isn't that of its inputs, a commit
unknown, of a checkout with changes, a ref or a short commit ID, or a commit not fetched. Neither a commit given, like
with `--at`, nor a branch authorizes the adoption.

The embargo branches, and the branches with their commits, are those of fixes under embargo: their builds go to the
private remote storage only, see [Remote storage](remote-storage.md), and [the design](embargo-design.md), for their
release. The embargo is lifted by a child of the tip tested in private, which only changes `embargo = "<name>"` to
`maintenance = "<name>"` in `xcraft.toml`: `--locked` refuses a commit declaring a maintenance branch with a parent
declaring an embargo when it gives another name, merges other commits, or changes other files or settings, so it keeps
the builds tested in private. See [the design of the build numbers](build-numbering-design.md).

## Previews

A preview gives users a feature before its release, on a branch `preview/<name>`, like `preview/qcow2`: from master,
merging it. It is developed as master is,
with `xcraft bump`, changelog entries and pull requests. Its first bump of a package adds a sub-number to master's
Release, `1.1.12` to `1.1.12.1`, which its next bumps increment, so that its releases are never master's. Its builds are final ones, of the packages it changes and of
those built against them, numbered after the highest number of master the preview merged for the same
epoch-version-release: `+b<n>.0.<name>.<c>`, master's number, `+b42`, or `+b42.1`, the name of the preview, which
`preview` of its `xcraft.toml` declares, and a counter of its builds on that number, from 1. The preview takes master's
numbers and builds only by merging the tip of master, as fetched: merging an older commit of master, or a topic
branch master merged, changes nothing, and neither does fetching a newer master once merged. `1+b42.0.qcow2.3.xcpng8.99` upgrades master's `1+b42`, and master's next
build, `1+b42.1` or `1+b43`, upgrades it. A release master never built, like one the preview bumped, gets
`+b0.0.<name>.<c>`. The other packages keep the builds of master. The names of the previews
are lowercase letters and numbers, starting with a letter: rpm compares `foo_1` and `foo1` as equal, and sorts the digits
of `.0` above the letters of the dist tag, which must start with one. The numbers have no leading zeros: rpm compares
`qcow02` and `qcow2` as equal too.

The builds of a branch of a preview are development builds of its numbers, `+b42.0.qcow2.4~1.dev`. A preview is told
by `preview = "qcow2"` in its `xcraft.toml`, which `xcraft branch preview qcow2` commits on its branch, and which its
branches have: `--locked` refuses it on a commit going to another branch, and its absence on one going to a preview,
the branch being the target of the pull request or the branch pushed in CI, or the remote branch in a pre-push hook.
Each official branch declares its line the same way, and none on master. Whether that branch is the main branch is
read from the `xcraft.toml` of the branch before the push, or as fetched, rather than from the checkout, which a
proposal may change: `--locked` refuses a checkout going to the main branch that names another one. A merge of master
into a preview conflicts like one into a branch of master: `xcraft build --ids` numbers `xcraft.builds` again, and the merge driver of the specs
moves the entries of the preview above master's, under master's new release. The entries master has too, with the same items, like a change of the
preview landed on master by a copy, are master's: once master has all the changes of a package, the preview takes
master's build of it. `--locked` refuses the build IDs of a preview on master or a maintenance branch, which a merge of
the preview would bring: its changes land by branches of their own. The compiler caches of a preview are its own,
`ccache/<release>/<name>/`, which its builds complete with master's. The hosts join and leave a preview with
`dnf distro-sync`. See [the design](preview-design.md).

## Version branches

The versions still supported but the next one have branches named after them, like `9.0`, while master makes the
next one, like 9.1. Each is numbered against itself, the `main_branch` of its `xcraft.toml`, and its maintenance
branches fork from it, are numbered against it, and are merged into it: `xcraft branch maint` names them after
`[publish] release` by default, like `maint/9.0`. Their numbers may be master's for other builds: the dist tag
of each version, of its macros, see `macro_files` in [How it works](how-it-works.md), tells their releases apart, and
a version is upgraded to the next one by the installer, which installs its packages again. A fix of several versions
is cherry-picked from one to the others, each numbering its builds, rather than merged. The publications of each
version are in `repos/<release>/` and `isos/<release>/`, and its compiler caches in `ccache/<release>/`.

Making the branch of a version, when master moves to the next one:

1. the branch, like `9.0`, at master's commit, with `main_branch = "9.0"` in its `xcraft.toml`;
2. on master, the next version: its dist tag and the version of the distribution, like `%xcpng_version 9.1` in the
   macro file of xcp-ng-release, `[publish] release`, `[iso] version` and `volid`; and the line of `main_branch`
   changed too, like `main_branch = "master"  # 9.1`, so that a merge of the version branch into master conflicts
   there, rather than bringing its `main_branch`;
3. on the version branch, once the upstream distribution makes its next minor release, if the version stays on its
   own: its repositories at their frozen copies, like `https://vault.almalinux.org/10.0/BaseOS/{arch}/os/` and the
   archive of EPEL's, for its lock to be updated still. Its pinned packages are in the upstream copy of the remote
   storage meanwhile.

## Development builds

While working on a package, a developer installs several builds of it on the same test host. Each one must upgrade
the previous one, and stay below the next real release. So the builds of the packages whose build ID is not the main
branch's, those changed, and those built against them, are development builds, by default: `+b<n>~<c>.dev`, below
the final build, `+b<n>`. The other packages get their final builds, fetched from the remote storage. `--dev NAME`, or
`$XCRAFT_DEV`, gives another name than `dev`.

`<c>` is a counter of the package and number, going up when the inputs of the build or the identifier change, so that
each development build upgrades the previous ones, whatever their identifiers, while a build of the same inputs is
cached: `1+b42~1.dev`, `1+b42~2.dev`, `1+b42~3.qcow2`, then `1+b42`. The counters are in `.xcraft/dev-builds.json`,
which `xcraft clean` keeps, so they are specific to the checkout. `$XCRAFT_DEV_COUNTER` gives the counter of all the
development builds instead, like the run number of a CI workflow, which only grows, as CI keeps nothing between its
runs. `--final` makes final builds, overriding
`$XCRAFT_DEV`, but not with `--dev`. On the main branch, all the builds are final ones. The development builds are
cached apart from the final builds, never pushed to the remote storage, nor taken from it; `xcraft status` shows them,
`clean` keeps those last built, `shell` installs them, and `repo` makes a repository of them for the hosts, see below.
`build --verbose` prints the paths of their RPMs. Their binary packages are compressed with zstd at level 3, rather
than at the level 19 of the final builds: their packaging takes a third of the time, for packages a third bigger,
which stay on the machine and its test hosts.

`xcraft repo <pkg>...` puts the development builds of the given packages alone in a repository, `repo-ID/` by default,
with a `xcraft-ID.repo` file for the hosts, which keep their usual repositories for everything else. Its
`priority=1`, the highest dnf documents, is that of XCP-ng's repositories: dnf would ignore the builds of a lower one,
of the packages these have. Their
dependencies are checked with our other current builds. `--dependents` adds the packages built against them.

With `--host`, as given to ssh, or as `ssh://[user@]host[:port]` for another port, and repeatable, xcraft copies the
repository to each host with rsync, through one SSH connection per host, which asks for its password once, if any, in
`/var/local/xcraft/ID/`, and installs its `.repo` file, and with `--upgrade`, it also upgrades the packages the host
has installed, and installs those obsoleting an installed package, replacing it, like `openvswitch3.7` replacing
`openvswitch`, warning about those it keeps in other builds than the repository's, like newer ones of another
identifier, and removes the `.repo` file then, for the host to keep its usual repositories only:

```
xcraft repo xen --dependents --host root@testhost --upgrade
```

`--install`, repeatable, installs a binary package of the given packages, which the host may not have, or upgrades it,
with what it requires from the host's usual repositories, and removes the `.repo` file too. It names the binary
package, as a package may build many, like `-devel` ones, and works with or without `--upgrade`:

```
xcraft repo test-ring0 --host root@testhost --install test-ring0
xcraft repo kernel --host root@testhost --upgrade --install perf-xcpng
```

For a host, the repository also has the main branch's builds of the given packages without development builds, with
a warning, to install them on a host which has other builds of them, like older ones.

`--vm` takes the VM `xcraft vm boot-iso` installed for the project, running, like after `xcraft vm start`, as a host:
root on its SSH port of localhost, without checking its host key, which each installation changes. `ssh-copy-id` with
that port spares typing its password each time.

Without `--host`, `--baseurl` gives where the hosts find the repository, for instance over http; by default, it is its
directory, to copy at the same place on the hosts. Bringing a host back to an earlier state, like after a change is
dropped, is up to the developer, like restoring a btrfs snapshot.

## Linking a package to its source tree

A patchset applies to the version the package has. To build a package from the tree of its project as it is, like a
branch of xapi on master, ahead of the packaged version, or of xs-opam-repo with it, `xcraft link` links the package
to the tree, its source tree, for the development builds of the checkout, until `xcraft unlink`:

```
xcraft link ../xs-opam-repo ../xen-api   # the packages named after their repositories, like patchset
xcraft link ../xen-api --package xapi    # or named
xcraft link                              # the packages linked
xcraft build xapi                        # xs-opam-repo from its tree, then xapi against it
xcraft repo xapi --host root@testhost --upgrade
xcraft unlink                            # or xcraft unlink xapi
```

The build of such a package takes the files of the tree, committed or not, untracked ones too, but those git ignores:
its spec is the package's, but its main archive is the tree, as `git archive` makes it, its patches are those of the
tree, as commits, and the `%setup` or `%autosetup` of `%prep` unpacking it, those of each branch of an `%if`, use the
directory of the sources of the previous build, that of their `%setup`, kept in the build tree, with the other archives
they unpack, `-a` and `-b`, synchronized with the tree: the files with other contents are written, those removed from
the tree removed, and the others keep their times, so that `make`, or dune, makes only what changed, like a build in
the tree. The rest of `%prep` runs as usual. The version and the release are those of the spec: the development builds
upgrade the hosts, like those of any change, see above. `git archive` leaves out the submodules of the tree, and the
files of its `export-ignore` attributes: the builds do not have them, unlike a build in the tree.

`xcraft shell` of such a package prepares its build tree the same way, and its `rpmbuild` archives the tree again, as
it is then, before running: the edits of the tree during the shell are unpacked by the next `rpmbuild -ba`, or
`-bp`, which keep the directory of the sources too, and overwrite those made in `BUILD/` meanwhile. On a builder, each `rpmbuild` of the shell first has the tree
pushed there again, and fails when it cannot be.

The tree is an input of the cache key of the builds of the package, but not of its build ID, which never changes
`xcraft.builds`: they are development builds, and so are those of the packages built against it. The links are a
setting of the checkout, in `.xcraft/links.json`, which every command shows; the final builds, `publish` and `push`
refuse them.

See [Iterating on a package](iterating.md) for how to use it, and
[faster development iterations](dev-iteration.md#incremental-builds-xcraft-link) for its design and measurements.

## Remote builders

A builder is a remote host building the packages of its architecture, natively, over SSH: another architecture than
the local one, rather than under emulation, or the local one, from a slow machine. The builders are the developer's,
configured out of the checkout, in `$XDG_CONFIG_HOME/xcraft/config.toml`, `~/.config/xcraft/config.toml` by default,
and overridden by `$XCRAFT_BUILDERS`, like `aarch64=ssh://arm64.example,x86_64_v2=`, an empty host for none:

```toml
[builders]
aarch64 = "ssh://builder@arm64.example"
```

`xcraft build --arch aarch64` then copies the checkout to the builder with rsync, uncommitted changes included, with
the counters of the development builds and the developer's key, runs the same xcraft there, with `uv tool run`, a
wheel of the local one for a development version, or `$XCRAFT_BUILDER_XCRAFT`, and copies its builds back into the
cache, with their logs, the lock and `xcraft.builds`: the same builds as local ones, of the same keys, which the other commands
use as they are. The development builds here the builder lacks, of the keys the packages have there, are sent to it
first, rather than made again there, like those of the dependencies built here: the remote storage never has them. So
are the source archives here it lacks that the remote storage does not have either, like those of the packages
imported here, from git LFS, not pushed yet. The source trees the packages are linked to, see
[Linking a package to its source tree](#linking-a-package-to-its-source-tree), are pushed there by git, as the commits
their builds take, to repositories in the state of the copy there, whatever the trees are, like worktrees: the first
time with their history, then what changed. The same commits make the same keys. The builder keeps its caches, and needs podman, rootless, gpg, git, uv, rsync and flock only, which
xcraft checks first, and `xcraft doctor` too. The commands warn when the home of its user, where the copies, the caches
and the images are, has less than 10 GiB free: a large build, like the kernel, may need more. `xcraft doctor --fix` provisions the builders that lack them, from an
SSH account with sudo only: it installs uv for the account, with the installer of uv, then runs the same xcraft there,
`xcraft doctor --fix --builder`, which installs the rest with the package manager of the builder, asking for the
password of sudo, and configures rootless podman. `--local` builds locally still. `xcraft shell` opens its shell on
the builder too, in the same copy, whose build tree the builder keeps, unless `--local`. `xcraft clean`
cleans the builders too, unless `--local`, with the same options, in their copies, which nothing else cleans: their old
builds, and their images. A builder out of reach is warned about. A builder makes development builds, signed by the developer's
key: `--final` and `--key` build locally. See [the design](remote-builders-design.md).

## Builds at once

`xcraft build` and `xcraft repo` build the packages independent of each other at once: `--jobs` of them, `-j`, or
`$XCRAFT_JOBS`. A package starts once those it is built against are done, the one starting the longest chain of builds
first, from the durations of their last builds. Each compiler already uses all the processors, but many builds use
them only part of the time: their configure scripts, links, tests and packaging, which the others fill. On 8
processors, all the development builds of XCP-ng took 43 minutes one at a time, 33 two at once, and 28 three at once,
the processors then busy 87% of the time: more at once compete for them, the large builds slowing each other down, for
little more. A build alone kept about 4 processors busy on average, so the default is a third of the processors,
rounded, 3 for 8, and one by 4 GiB of memory at most, as each build runs its compilers on all the processors, and
links the large packages with LTO: 1 on the 4 processors of a CI runner, 5 for 16. Only measured with 8 processors:
the longest chain of builds, about 11 minutes there, bounds the gain of more processors.

Only the containers of the builds run at once: xcraft does the rest one package at a time, like the recordings in the
lock and in `xcraft.builds`, and the checks and caching of the builds. Each build has its own repository of the builds
of its dependencies, `.xcraft/repos/<package>`, under a repository id of its own: the containers share the cache of
dnf, whose metadata of another build's repository would otherwise replace its own, between the refresh and the
installation of its build root. A build finding what changes the build root of another one, like its dynamic
BuildRequires, has it built again, as one at a time.

On a terminal, a main line shows the progress of the builds, by their expected durations, how many are finished out
of those to build, without the packages cached or fetched, and the time left, the rest of the builds replayed by their
expected durations; and a line below it for each running build, with its elapsed time over its expected one, its step,
like `%build`, and the last line of its log, like cargo-nextest, and the other activities meanwhile, like indexing a
repository:

```
⠏ Building [12m04s] ━━━━━━━━━━━━━━╺━━━━━━━━━━━━━━━ 11/43, ~9m30s left
    [ 4m12s ~7m40s] kernel       %build    LD [M] drivers/net/ethernet/intel/ice/ice.ko
    [6m40s ~10m50s] openvswitch  %check    2154: ovn -- load balancing ok
    [ 1m02s ~4m03s] xs-opam-repo %install  Wrote: /build/RPMS/x86_64/xs-opam-repo-6.99.0…
```

The errors and warnings of the builds show above it, after the name of their package, like docker compose:
`openvswitch | warning: …`, as with `--verbose` the whole logs, and the findings of rpmlint. In CI, without the board,
the same lines show, and every minute each build still running, with the last line of its log.

## Builds without their tests

`--nocheck`, for `xcraft build`, `repo`, `iso` and `vm boot-iso`, builds the packages without running the tests of their
specs: rpmbuild skips `%check`, with the same build roots, for faster iterations. Those builds are cached with a
`nocheck` mark: the builds without `--nocheck` make them again, with their tests, `xcraft status` shows them unchecked, `xcraft push` never pushes them, and
the ISOs made with them are cached apart. The packages fetched from the remote storage keep their builds, made with
their tests. It cannot be used with `--final`.

## Lint

rpmlint, with Fedora's rules, lints the specs of the packages to build, before their builds, and their binary
packages, but the debug ones, before they are cached: its errors fail the final builds, its warnings only show. The
development builds only show what it finds, so that a developer can iterate, and a warning names those with errors
at the end, which would fail their final builds, like those of CI; `--lint` fails them too, and `--no-lint` skips the
lint, to build faster while iterating: it takes nearly a minute on a large package like the kernel.
`xcraft lint` lints the specs of packages, and the binary packages of their builds, when they are built, without
building: the development builds, or the final ones with `--final`.

It runs in the lint image, the build environment image with rpmlint, of the versions pinned in the lock, see
[lock-design.md](lock-design.md), and the static binaries of specls and ShellCheck, pinned by xcraft, see below,
natively, for all the architectures: what it finds in the binary packages does not depend on theirs. The specs are
parsed for the host's.

xcraft adds its own checks to rpmlint's, in `xcraft/rpmlint/`, installed in the lint image:

- `versioned-build-directory`, an error: the sources unpacked in a directory named after their version, at the
  `%setup` or `%autosetup` setting it. The compiler cache hashes the working directory of the compilers, with `-g`,
  and the paths of their command lines: a new version compiles everything again. `-n %{name} -C` unpacks them in a
  directory without the version, whatever the top directory of their archive.
- `literal-build-id`, a warning: a literal build ID, `+b<n>`, out of what a `Provides` declares, a comment or the
  changelog. A development build, `1+b2~1.dev`, compares lower than its final build, `1+b2`, and matches other patterns:
  a build comparing the releases of its dependencies, made the same against their development builds as the main
  branch's, is reused for their final builds, with which it could go otherwise, see [Reusing builds](#reusing-builds);
  and a development build does not satisfy the dependencies its final build does. Compare the versions without the build
  IDs, or check a capability both builds provide.

The BinariesCheck of rpmlint analyzes the ELF files of the programs and libraries, but not those of the kernel modules.
Its checks of the dependencies, rpaths, PIE and calls to libc do not apply to the modules, and their analysis took most
of the lint of the kernel. The other checks still look at the modules, like their permissions.

Its configuration is in `lint/`, out of the package directories, which stay as imported:

- `lint/rpmlint.toml`, for all the packages, over Fedora's, like the checks to disable, or other filters, but
  `ReleaseExtension`, set by xcraft to what `%{autorev}` starts, `+b<n>`, and what follows it, like the rest of
  `%{dist}`: the latest changelog entry is compared with the version-release of the packages without it;
- `lint/<package>.rpmlintrc`, the filters of a package, with `addFilter("<regex>")`, after those of its upstream
  rpmlintrc files, in its directory, if any. rpmlint runs once per file, for the filters of a package not to hide
  what the others find, and as many at once as the processors. The filters unused, like those of the binary packages
  when linting a spec, are not reported.

### In the editors

`xcraft lsp` runs [specls](https://github.com/glehmann/specls), the language server of the specs, in the lint image, on
stdin and stdout, for the editors speaking LSP, from the directory of the project:

- the findings of rpmlint as the spec is typed, with the same rules, explained on hover, and a fix filtering them in
  `lint/<package>.rpmlintrc`. rpm parses the spec as it is typed, running its code, without network, with the project
  read-only, but `lint/`;
- the findings of [ShellCheck](https://www.shellcheck.net/) in the scripts of the spec, like `%build` and `%post`.
  `xcraft lint` doesn't report them;
- the findings of all the specs of the project, as on disk, for the diagnostics of the workspace, like Helix's
  `space-D`, linted again when the specs, the rpmlintrc files or `lint/rpmlint.toml` change, when the editor reports
  it, like Helix;
- the definitions of the macros, those of the spec, and those of the image, copied to `.xcraft/lsp/macros/` for the
  editor to open them, like the project's, in `/etc/rpm/macros.xcraft`;
- the outline, folding, completion, links to the sources and patches, rpm's manual on hover, from the host's
  `/usr/share/doc/rpm/spec.md`, if any, and a new changelog entry of git's `user.name` and `user.email`;
- the completion of the dependencies with the names of the packages of the project first, then with those of the
  upstream packages and the capabilities specs require, like `pkgconfig(glib-2.0)`, and their version and summary on
  hover: those of the locked versions, and the latest of the others, which the lock gets once a spec requires them.
  xcraft lists them in `.xcraft/lsp/packages/` when the language server starts, again only when the lock changed;
  specls offers them once listed.
- the code actions of xcraft's commands on the specs, as they are in the editor:
  - "Bump the release of <package>", see `xcraft bump`, for you to fill in its changelog entry, with its warning when
    the branch bumped it already;
  - "Update <package> to <version>", once you typed a newer version in its `Version`, or the macro it is, than the one
    of its latest changelog entry: `xcraft bump --version`, which resets or bumps the release, adds the changelog entry, updates
    the packages of the same version, and downloads the archive of their `Source0`;
  - "Resolve the conflicts of the release and changelog of <package>", when it has conflict markers, see
    `xcraft resolve`.

  The editor takes the files they change as an edit, which you save, or which its undo reverts, and shows the
  messages of the command: the files on disk stay as they are. The edit replaces only the blocks of lines that change,
  so the cursor stays where it is outside them. The commands are `xcraft.bump` and `xcraft.resolve`
  too, for the editors running the commands of a language server: they take the URI of the spec, or change the latest
  one opened or changed, and `xcraft.bump` takes the new version, like `:lsp-workspace-command xcraft.bump "2.3.1"`
  in Helix.

When specls can't start, like when the lint image can't be made, the language server shows the error, which is the
diagnostic of the specs opened too, and still offers the code actions of xcraft's commands.

With Helix, in `.helix/languages.toml`:

```toml
[language-server.xcraft]
command = "xcraft"
args = ["lsp"]

[[language]]
name = "rpmspec"
language-servers = ["xcraft"]
```

`xcraft lint --spec <file>` lints one spec, of a package, as it is on disk, with the same rules, or several with
several `--spec`, and only prints what rpmlint finds in them, `<spec>:<line>: <E|W>: <check> <details>`, or without the line for the whole spec, for the scripts,
like the hooks of git, and the editors, through a linter wrapper like efm-langserver. rpm's errors parsing the spec,
which rpmlint reports as `specfile-error` without their line, get the line rpm gives, like `line 12: Unknown tag`, or
the one rpm quotes, like the changelog entry of `bad date in %changelog`: in under a second, as it neither resolves the packages, nor lints the builds. It fails on
errors.
