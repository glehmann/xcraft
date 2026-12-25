# Design: the locks of the dependencies and of the builds

Status: implemented, the lock of the dependencies, and [the lock of the
builds](#the-lock-of-the-builds-xcraftbuilds), with the build IDs and what the builds record.

## What the locks are for

The builds of our packages, the image they are built in, the published repositories and the ISOs depend on upstream
packages: AlmaLinux's and EPEL's. Their repositories change every day. **The lock of the dependencies**,
`xcraft.lock`, decides which upstream packages they get, so that:

- a build gets the same upstream packages on any machine, today or in a year: what the build keys cover, see
  build-keys.md;
- an update is a commit, reviewed like any other, and its impact known before building: the packages whose build
  roots change, so whose keys and build IDs change;
- every architecture gets the same versions, from one lock, computed on any machine.

It is the only source of the upstream versions: the repositories are pools to take the locked packages from, see
upstream-mirror-design.md for our copy of them.

**The lock of the builds** says which build of each package of ours a commit has, its build ID, and what its builds
found that its spec does not say, which the resolution needs before building: one file, `xcraft.builds`. Before it,
the build IDs were a file by package, and what the builds found in `xcraft.lock`, see [Problems](#problems).

# The lock of the dependencies: `xcraft.lock`

## What it has

One file, for all the architectures, written by xcraft only, one line by entry for readable diffs and merges:

| Table | What | Written by |
|---|---|---|
| `[sources]` | the version-release of each upstream source package used, the same on all the architectures | `prepare()`, for those needed and not locked yet, dropping those no pin uses any more; `xcraft lock --update` |
| `[binaries.<arch>]` | the pin of each upstream binary package used on `<arch>`: its EVR, architecture, the SHA-256 of its RPM, and its source package | `prepare()`, for those not pinned yet; `xcraft lock --update`, again |
| `[image]` | by architecture, the upstream binary packages of the build environment image | `prepare()` |
| `[root]` | by architecture, the upstream binary packages of the root of the image, where the builds run | `prepare()` |
| `[roots]`, `[roots.<arch>]` | by package of ours, the upstream binary packages of its build root, but the root's | `prepare()` |
| `[runtime]` | by architecture, the upstream binary packages of the published repositories | `prepare()` |
| `[iso]` | by architecture, those of the tools making the ISO, but the image's | `prepare()` |
| `[sign]` | by architecture, those of the signing image, but the image's | `prepare()` |
| `[lint]` | by architecture, those of the lint image, but the image's | `prepare()` |
| `[unsigned]` | by architecture, the pinned packages of the repositories of `gpgcheck = false`, whose signatures are not checked | `prepare()` |

and `version`, the format, `lock.FORMAT`: 4. This xcraft also reads the formats 1, without `[sign]` and `[unsigned]`, 2,
without `[lint]`, and 3, without `[root]`, and writes them in the format 4.

They say what we take from upstream. What the builds of our packages found, which the specs do not say, is in the lock
of the builds, see [What the builds record](#what-the-builds-record).

### Versions: `[sources]`

One version by upstream source package: on each architecture, the resolution only sees the binary packages whose
source package has that version, from the metadata of the repositories, but the suffixes of `release_suffixes`, like
AlmaLinux's `.alma_altarch` rebuilds for x86_64_v2, see `metadata.canonical()`. So nothing is to align between the
architectures.

A source package needed and not locked yet, like for a new BuildRequires, is locked in the latest version all the
architectures have, or else the latest one of the first having it, see `lock.choose_versions()`. Of a repository with
a `source_baseurl`, only a version whose source package is published, in its source repository or the copy of the
storage, see `resolution.latest_versions()`: the published repositories need it. A newer one without, like one
AlmaLinux published without its source package, is held back, and `xcraft lock --update` says so; a version locked
without goes back to the latest one with.
A source package no pin uses any more, like that of a package published no more, leaves the lock when it is
recorded: needed again, it is locked again, in the latest version.

### Pins: `[binaries.<arch>]`

Each upstream binary package used on an architecture, by name: `<evr> <arch> <sha256> <source>`, from the metadata of
its repository when it was pinned. A pin stays until `xcraft lock --update` pins its source package again, even when
the repositories publish other contents of the same version: the builds get the RPM of the pin, or fail. The resolution
does not see those other contents, whose dependencies may differ, when a repository, or our copy, has the pinned ones;
when none has, what they change, like a build root, is not recorded: it is an error, telling what pins them again, and
the lock keeps what it has. So is another change of what installs them, like a new BuildRequires, as whose dependencies
are whose is not known; but for those of the root of the image, only a build root with a new package they name, like by
`(foo if bar)`. A resolution giving another version or architecture of a pinned package fails too, rather than
pinning it.

The pinned RPMs are downloaded once by machine, into a store the projects share, checked against their SHA-256 there
and before use, and installed from a repository of the pins only, see `xcraft.buildenv.pinned`. Our copy of the upstream
packages keeps those the repositories drop, see `xcraft.buildenv.upstream_copy`.

A table has one pin by name, of the package dnf chose: another architecture of the same name, like a multilib i686
package, or another version, which another build root needs, is refused, as it needs another format.

### What is pinned: `[image]`, `[root]`, `[roots]`, `[runtime]`, `[iso]`, `[sign]`, `[lint]`

What is installed, by name, each pinned:

- `[image]`: the packages of `packages` of `xcraft.toml` and those xcraft needs, over the base image, without weak
  dependencies, like the Containerfile installs them;
- `[root]`: those of `packages` alone, in the root of the image where the builds run, without weak dependencies;
- `[roots]`: for each package of ours, what `dnf builddep` installs for its BuildRequires and dynamic BuildRequires,
  but the root's and ours, with what our packages it gets require. With weak dependencies, but a recommendation of one
  of our own packages alone does not put it in a build root: the packages built before another are those it requires,
  and a build needing more has a BuildRequires on it;
- `[runtime]`: what the published repositories need for our packages, the extra ones of `[publish]`, and those of the
  installer of `[iso]`, each resolved alone, the installer's together;
- `[iso]`: the tools making the ISO, by architecture: on x86_64, it boots with isolinux, on BIOS, and GRUB's x86-64
  CD image, on UEFI, and has memtest86+, of x86 only; on aarch64, GRUB's arm64 one, on UEFI only, with xorriso,
  mtools, dosfstools and kmod. What the installer installs is in `[runtime]`, on every architecture;
- `[sign]`: rpmsign and gpg, over the image, for the signing image, apart from it so as not to change the build keys:
  rpm-sign of the version of the locked rpm;
- `[lint]`: rpmlint, with Fedora's configuration, over the image, for the lint image, likewise: its rules change with
  the lock only, as its errors fail the final builds, see [Lint](builds.md#lint).

`[unsigned]` lists the pins a repository of `gpgcheck = false` has, of the same checksum, as resolved: the others are
checked against the keys of the repositories before they are installed or copied, see `pinned.check_signed()`. A pin
the resolutions no longer find keeps what the lock has.

They are resolved by dnf, without installing anything, natively for every architecture, against the upstream
repositories in the locked versions, our copy of them, and a repository of the metadata of our binary packages, written
from their specs and what their builds recorded, see `xcraft.buildenv.resolution` and `buildenv/scripts/resolve.py`. The
build roots are resolved on the root installed, like `build.sh` installs them: dnf reads an rpmdb of the root, made
natively by rpm from its pinned RPMs, their headers only, without their scriptlets, for any architecture without its
image, and cached by the pins of the root and how their RPMs are checked: the packages not signed, and the keys of the
repositories. A build root is resolved in one transaction, and `build.sh` installs it in several, with the pinned
packages only: the distro-sync of ours replacing packages of the root, the static BuildRequires, the dynamic ones, then
ccache. Their results differ rarely, like when the distro-sync installs a recommendation a build requirement conflicts
with, but only the pins tell, which the resolutions decide: the build then fails, with the error of dnf. A build root
from which dnf removes packages of the root, which `[roots]` cannot record, is an error, but for those a package of ours
obsoletes, like almalinux-release, which xcp-ng-release replaces: the specs tell them, and `build.sh` replaces them with
the distro-sync of ours. The results are cached by all they are resolved from, the epoch-version-releases of our
packages too: whether dnf resolves the same with another version depends on what it can install with it, which only dnf
can tell. A new release resolves them again, and going back to a former one finds its resolution in the cache, or in the
remote storage, by its key. The architectures not cached are resolved at the same time.

### What the builds record

In the lock of the builds, see [`xcraft.builds`](#the-lock-of-the-builds-xcraftbuilds). The resolution of the build
roots, before building, needs what only builds know:

- the packages the requirements rpm generates resolve to, like `lzo` for `xen-dom0-libs`, which links against it: a
  package built against `xen-dom0-libs` gets `lzo`. By name, not by capability: many have hashes, like `ocaml(Stdlib)
  = <hash>`, which change on rebuilds;
- the capabilities rpm generates that our specs require, like `pkgconfig(xenctrl)`, or the upstream packages, like
  the sonames of `device-mapper-libs`, which `device-mapper-multipath` requires: the metadata of ours, from the specs,
  does not have them, and the build roots would take the upstream packages of the same names instead;
- the dynamic BuildRequires: rpm only knows them by running the script of the spec, in a build.

The builds record them, from the headers of what they made and the source packages `rpmbuild -br` made, without the
release suffixes of the builds, so they do not depend on build numbers, nor the provides the specs declare. A build
made elsewhere and fetched records them too, before it is used. The shared entries are those of the first architecture
of the configuration, and of the others while it has none; an entry of `<arch>` replaces the shared one there, when it
differs, see `lock.Recorded`.

What a build records can change its build root: it is then not cached, and built again after what it needs now.

## How it is written

- **`prepare()`**, which the commands run first: it locks the source packages needed and not locked yet, resolves the
  images, the build roots, what is published and the ISO tools of all the architectures, records them, pins the
  packages not pinned yet, and drops the entries of packages and binary packages gone.
- **The builds** record what they found, in the lock of the builds, then `prepare()` again for what it needs.
- **`xcraft lock --update [packages]`** locks the latest versions all the architectures have, and pins their binary
  packages again, even of the same versions; **`--outdated`**, for CI, says whether it would change versions.
- **`--locked`**, for CI, forbids any change: of the lock, and of the build IDs, see builds/buildid.py.

The lock is changed from the lock as read, and saved only if it did not change meanwhile, by another command, holding
the project exclusively: changed again from the new one otherwise, see `resolution._saved()`.

## How it is read

- **The resolution**, for the versions, with the records of the lock of the builds.
- **The image** has its pins, `pins.list`, and installs from the repository of the pins only, like the builds and
  xcraft shell: other pins make another image.
- **The builds** install from the repository of the pins of their image and build root, and check what they installed
  against the pins, by name, version and architecture, see `checks.record_build()`.
- **The build keys** cover, for each architecture, the pins of the image and of the build root, and from the lock of
  the builds, the dynamic BuildRequires and the records of the binary packages of ours it is built against, see
  `buildkey.lock_inputs()`. So
  an update changes the keys of the packages it reaches, and their build IDs, see builds/buildid.py;
  `xcraft reuse --built-against` keeps their builds instead, for an update like an ABI compatible fix.
- **Publishing and the ISOs** take `[runtime]` and `[iso]`, pinned, and check them installable.
- **Our copy of the upstream packages** copies the pins, and their source packages.

## Merge conflicts

A merge, a rebase or a cherry-pick of branches that both changed the lock can leave conflicts in it, git's or jj's,
whatever their style. Most of the lock is resolved from the rest, and only `[sources]` and `[binaries.<arch>]` are
choices. So the lock in conflict is read as the merge of its sides, see `lock.parse_lock()`:

- each source package in the newer version of the sides, and each pin in the newer one: `xcraft lock --update` chose
  it on its side, while the other kept an older one. The commands warn about those the sides locked in other versions;
- the other entries when all the sides have them the same, and pin their packages: the lines merged without conflict
  may have dropped the pins of packages that the entries of a side name. `prepare()` resolves those left out again,
  from the pins.

`prepare()` writes the lock without its conflicts first, see `lock.resolve_conflicts()`, and so does `xcraft resolve`,
without packages. `--locked` refuses a lock in conflict, rather than resolving it: CI tests what was committed.

## During a command

What a command reads of the packages has two lifetimes:

- **The specs**, as parsed, are read once by platform, in `Project.specs`, which the project on all its platforms
  shares, see `Project.parsed`: what the builds find does not change them. The builds take the hashes of the package
  directories once too, at the start, see `buildkey.directories()` and `scheduler._Run`: a package edited meanwhile, or
  one of its dependencies, fails rather than being built from other files than its key covers.
- **What the locks give**, `Project.packages`, `spec_deps` and `deps`, the specs with the records of the lock of the
  builds and the build roots of the lock, is computed once by `Project` object, and forgotten by `refresh()` after a
  change of the locks: by `checks.record_rpm_deps()`, `resolution.lock_sources()`, and `prepare()`, for the build roots
  it records, which `checks.record_dynamic()` runs. `all_platforms()` and `on_host()` give new objects, which compute it
  again.
- **The keys** come from one read of both locks, see `buildkey.Inputs`. `scheduler._Run` computes them again, after
  `prepare()`, when the content of the locks changed, still with the hashes of the start, and `build()` plans the
  builds again, as long as they find more of what changes the build roots of others, see `scheduler.REPLANS`.

The builds change the lock of the builds first, holding the project exclusively, from the file as read, then
`prepare()` the lock, holding the project only to save it, see `resolution._saved()`, resolving out of it.
The two files are written apart, each one atomically, not together: a command stopped between them leaves records
without the build roots they need, which the next `prepare()` resolves and pins.

# Before the lock of the builds

## Problems

### What our builds record is in the lock of the dependencies

`[requires]`, `[provides]` and `[buildrequires]` are about our packages, not upstream: they change when one of ours
changes. In xcp-ng-dist, `[provides]` has 105 entries, and 103 of them have the version of a package of ours:

- 97 its own name, `host-installer = 11.0.26-0.ydi.26.xcpng8.99`, which rpm gives every binary package: needed as two
  subpackages of host-installer require it;
- 5 its own name for its architecture, `libempserver(x86-64) = 1.1.1-2.xcpng8.99`;
- 1 a versioned provide of another name, `xapi-storage = 26.4.0-1.3.xcpng8.99`, of `python3-xapi-storage`;

and 2 are files, `/usr/sbin/ssmtp` and `/usr/sbin/oxenstored`. So:

- bumping a package of ours changes `xcraft.lock`, which its build records, and CI refuses until it is committed;
- two branches changing different packages of ours change the same lines of it, and may conflict;
- a diff of it mixes the choices of upstream packages, to review closely, with bookkeeping of our builds.

### The self-provides are recorded

The 102 provides of a package's own name, and of its name for its architecture, are what rpm always generates for a
binary package, from its spec: the specs as parsed have them already, like `xapi-storage = %{version}-%{release}`
that `python3-xapi-storage` declares. They were recorded as the recording compared the provides of the builds, with
their release suffixes, to those the specs declare, without.

### The build IDs are many files

The build IDs had a file by package, 44 in xcp-ng-dist: an upstream update, or a change of a package many others are
built against, changes dozens of them, which fill `jj status` and the diffs.

# The lock of the builds: `xcraft.builds`

`xcraft.lock` has what we take from upstream only, and `xcraft.builds`, next to it, what concerns our builds: the
build ID of each package of ours, and what its builds found, which change in the same commits.

## Format

```toml
# written by xcraft: the builds of our packages, and what they found that the specs do not say

# blktap
blktap.build = 1
blktap.key = "40a65458edaa2088a8c630126382621a91116754e4d3648931cca4e1738975a1"
blktap.requires."blktap" = ["libaio", "openssl-libs"]

# xen
xen.build = 2
xen.key = "2aff59e6ebed1aaeac4c6b79d10a107cac486fdfa2e6f0eedb52e6f3b2707827"
xen.requires."xen-dom0-libs" = ["e2fsprogs-libs", "lzo", "xen-libs"]
xen.provides."xen-devel" = ["pkgconfig(xenctrl) = %{version}"]
xen.aarch64.requires."xen-dom0-libs" = ["e2fsprogs-libs", "xen-libs"]

```

TOML, which reads it as a table by package. The layout is for merges and history, with plain line-based merges, as
jj does not use git's merge drivers:

- **each line starts with the name of its package**, as dotted keys rather than tables, so that a change says which
  package it is of, and no two lines are the same, which could make a diff pair the wrong lines;
- **a comment line with the name of the package before its lines**: a line no change of another package touches, so
  that their changes are never next to each other, which conflicts;
- **a blank line after the lines of each package**, the last one included.

`build` and `key` are the build ID, its number and its key, and `accepts`, only for a build reused, the key it is
accepted for; `buildrequires`, `requires` and `provides` are what the builds recorded, as the lock of the dependencies
had them, and `<arch>.` the entries of an architecture that differ. The lock of the dependencies keeps its tables of
[what we take from upstream](#what-it-has): `[roots]` is by package of ours, but it is what we pin from upstream for it,
which an upstream update changes for many packages at once, and its review goes with the pins.

## Build IDs

The key covers what makes the package, on all the architectures, see build-keys.md; the number goes in its release,
`+b<number>`, see builds/buildid.py:

- a package keeps the build ID of the main branch where the current branch forks from it while its key is the same,
  and gets the next number of the fork's otherwise: the numbers the main branch gave since do not count;
- on the main branch, a changed key needs a greater number than the previous commit's, so that a number is never given
  to two builds, even by a merge conflict resolved by keeping one side;
- two branches changing the same package both take the next number, so their lines conflict on merge: on purpose,
  the merge is built again, with a new number;
- `--locked`, in CI, forbids any change.

## Merges

Tested on a file of five packages, with git 2.54, `git merge` and `git rebase`, and jj 0.44, a merge, `jj new a b`,
and `jj rebase`, which all gave the same results:

| Changes of the two branches | Merge |
|---|---|
| two neighbour packages bumped | clean |
| the last line of a package, and the first one of the next | clean |
| a line added at the end of a package, the next one bumped | clean |
| a package added just before a package bumped, or just after one changed | clean |
| a package removed, the one before or after it bumped | clean |
| the first package bumped and one added at the start; the last one bumped and one added at the end | clean |
| two packages added in different gaps | clean |
| the same package bumped on both sides, to the same number or not, or bumped on one and reused on the other | conflict, as wanted: the build ID |
| the same package, its build ID on one side, its records on the other | clean, see below |
| an upstream update bumping all the packages, and a change of one of them | conflict on that one, built again anyway |
| two packages added in the same gap | conflict |

Without the comment lines, a package added or removed next to one bumped conflicted, and so did the last package bumped
with one added at the end without the last blank line; two blank lines instead of the comment did not help either.

A package's records changing on a branch where its build ID does not is not a case in practice: what a build records
changes with what it builds, so with its key. If it happens anyway, the merge mixes a build ID with records of another
build, which the keys of the packages built against it cover: `--locked` refuses it, until built again.

The one loss, against a file by package: two branches adding packages that sort into the same gap conflict, which is
resolved keeping both. Otherwise, xcraft reads a file in conflict without the lines of the packages the conflicts touch:
building gives their build IDs again and records what their builds find; `--locked`, in CI, refuses a merge not built
again.

## History

A change of a package names it on each line, so its history is that of its directory and of its lines:

```
jj log -r "files('base/xen') | diff_lines(regex:'^xen\.', 'xcraft.builds')"
```

as tested, with `diff_lines()`, which replaces `diff_contains()` in jj 0.44. git finds the changes of the lines with
`git log -G '^xen\.' -- xcraft.builds`, but cannot list them with those of the directory in one command: `-G` filters
all the commits. `xcraft history xen` lists them both, with git, like the rest of xcraft, for those who do not use jj,
and since jj's revset aliases cannot build those patterns from a name.

## The versions of ours, out of the records

- The provides the specs declare are not recorded, the self-provides included: the specs as parsed have
  `<name> = <evr>`, and `<name>(<isa>) = <evr>` for those of an architecture, like rpm makes them, and the recording
  compares them without the release suffixes of the builds, see `buildlock.recordable()`.
- A recorded capability with the EVR of its binary package, or its version, has it as `%{evr}`, or `%{version}`, put
  back when reading, see `buildlock.locked_packages()`: like `pkgconfig(xenctrl) = %{version}`.

So a bump of a package of ours changes its spec and its `build` and `key` lines, as its key changes, but nothing else:
what it recorded only changes when what it generates changes, like a new library linked, or when one of our specs starts
requiring something it provides.

## Writing and checking

- The builds write their package's lines, and `update()` of builds/buildid.py the `build`, `key` and `accepts` lines,
  from the file as read, holding the project exclusively; `prepare()` drops the packages and binary packages gone.
- A merge conflict of the file, git's or jj's, drops the lines of the packages it touches when read: `update()` gives
  their build IDs again, and their builds record again.
- `--locked` forbids any change of either lock. What the builds record is kept in memory, for them to go on, and shown
  at the end with the `xcraft lock --set` commands recording it, see [Dependencies](dependencies.md).
- `xcraft lock` shows both.

## Keys and build IDs

The keys cover the same inputs, by architecture, but the records as `xcraft.builds` has them: without the provides
the specs declare, and with the placeholders, which the build IDs of the packages built against cover. A bump changes
the keys of the packages built against the one bumped, through its build ID.

## Workflows

- **A bump of a package of ours:** its spec, and its `build` and `key` lines.
- **A new BuildRequires, of an upstream package not locked:** its spec, `xcraft.lock`, which locks and pins it, from
  `prepare()`, and its `build` and `key` lines.
- **A package of ours linking a new library:** its build records it in its lines; the packages built against it get the
  library in their build roots, in `[roots]`, and new build IDs.
- **An AlmaLinux update:** `xcraft.lock`, `[sources]`, `[binaries]` and `[roots]`, and the `build` and `key` lines of
  the packages it reaches.
- **A new architecture:** its pins in `xcraft.lock`, and its own differences, if any, in `xcraft.builds`, by its first
  builds.

# Alternatives considered

- **A file by package, for its build ID and for its records:** two packages added in the same gap
  merge, but the files of the build IDs stay many, and those of the records double them; the history of a package is
  that of its files, without a regex. Its records in the file of its build ID would conflict with its build ID, which is
  the same with one file as the changes of a package's records come with a new build ID.
- **Tables by package, `[xen]` then `build = …`:** merges like the format chosen, but the lines of a change do not name
  their package, so its history needs the whole diff.
- **The records in the package directories**, like `base/xen/recorded.toml`: the hash of the directory, in the key,
  would cover what the build records, so a build would change its own key.
- **A git merge driver** resolving the conflicts of the lock of the builds: jj does not use them.
- **Only the versions out of the records, kept in `xcraft.lock`:** it would not change on bumps, but would still mix
  our bookkeeping with the upstream choices, and conflict between branches changing different packages of ours.
- **No records, building first:** the keys would only be known after building on each architecture, which the single
  lock of the dependencies was made to avoid.

# Open questions

- **Placeholders beyond `%{evr}` and `%{version}`:** a provide whose version follows another source, like a bundled
  library, stays as recorded, and changes the lock of the builds when it changes, as it should.
- **Determinism:** the resolution must give the same result everywhere. The locked versions fix the candidates, but dnf
  chooses between providers of the same capability. If one is ambiguous, `xcraft.lock` records the choice.
- **Errors of the resolution:** some dnf errors have no message, like the one of an image whose pinned packages are in
  no repository anymore: they should name the packages, and a failed resolution should not be cached.
