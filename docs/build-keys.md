# Build keys

A build key identifies what a build of a package is made from. Two builds with the same key are made from the same
inputs, so one can stand for the other: a build of CI is fetched rather than built again, on any machine, and a cached
build is reused rather than built again. A build key that misses an input that changes what a build makes is a bug:
it would reuse a build made from other inputs. An input it covers needlessly only costs builds.

This document specifies them; `xcraft/builds/buildkey.py` implements this specification, a function by section, and
nothing else computes them: `xcraft.builds.buildid` numbers the builds by them, and `xcraft.builds.cache` caches the
builds by them. `xcraft status --inputs <package>` shows the inputs of the key of a package, as hashed, see
[Checking a key](#checking-a-key).

## The build ID

The build ID of a package is in `xcraft.builds`, committed: its build number and its build key, its `build` and `key`
lines, and with a reused build, the key it accepts, its `accepts` line, and how, its `reused` line, see
[Reuses](#reuses). The build number is in the releases of its builds, see [The cache key](#the-cache-key). How the
numbers are given is in `xcraft/builds/buildid.py`; this document is about the keys.

## The build key

The build key of a package is the SHA-256, in hexadecimal, of:

```text
<inputs> \0 <package name>
```

where `<inputs>` is the JSON of an object with, for each package of its [component](#cycles), its name, and its
inputs, an array of:

1. **The package directory**, `base/<package>/`: its hash, see [The package directory](#the-package-directory).
2. **The recipe**: its hash, see [The recipe](#the-recipe), the same for all the packages.
3. **The lock**: an object with, for each architecture of `platforms` in `xcraft.toml` the package is built for, its
   RPM architecture, like `x86_64_v2`, and an array of what the locks have for the package there, see
   [The lock](#the-lock): not those its spec excludes, with `ExclusiveArch` or `ExcludeArch`.
4. **The dependencies**: the packages of ours its build is built against on any architecture, see
   [The dependencies](#the-dependencies), out of its component, sorted by name, each as an array of its name, its build
   number and its build key.

The JSON has its object keys sorted, and Python's default separators, `, ` and `: `, with non-ASCII characters
escaped: `json.dumps(inputs, sort_keys=True)`. See `buildkey.key()` and `buildkey.Inputs`.

The key does not depend on the architecture running xcraft: it covers what all of them have, so the build IDs, shared
by all the architectures in `xcraft.builds`, are the same computed on any of them.

## The package directory

The hash of a package directory is the SHA-256 of, for each file below it, but its `origin`, in the order of their
paths:

```text
<path relative to the directory> \0 <True|False: whether its owner may run it> \0 <the SHA-256 of its content, 32 bytes>
```

A symbolic link is the file it points to, which must be a file of the project: one out of it would make the key depend
on the machine, and a link to a directory, or to nothing, is refused. The empty directories are not in it, nor in git.
The spec, its patches, and its `sources` manifest, which has the SHA-256 of the archives, so the archives are covered
without being in git. See `buildkey.directories()`, with `xcraft.packaging.specs.hash_dir()`, which the cache of the
parsed specs uses too.

The build tree has exactly what the hash covers, from the same reads of the files, and nothing more, see
`rpmbuild.prepare_tree()`: the main spec in `SPECS/`, the other files in `SOURCES/`, but the `sources` manifest, whose
archives are there instead. The files have the mode 0644, or 0755 when their owner may run them, the archives 0444, the
directories 0755, and all of them the same time, `STAGED_TIME`, 1980-01-01. A build whose package directory does not
have the hash of its key when its tree is made fails, rather than being cached under a key of other files: the same
key, the same tree, whatever the checkout, its umask, its file times, and its empty directories.

A package linked to its source tree, see
[Linking a package to its source tree](builds.md#linking-a-package-to-its-source-tree), has the hash of its directory
with the tree: the SHA-256 of the JSON of the array of the hash of the directory, the commit `git archive` makes its
archive of, `xcraft.packaging.links.FORMAT`, and the SHA-256 of `buildenv/scripts/sync.py`, which synchronizes the
directory of its sources with it. Its build ID is of its directory alone: a tree never changes `xcraft.builds`. Its
build tree keeps the `BUILD/` of the previous one, which only the files of the tree change, see
`xcraft.packaging.links`.

## The recipe

The recipe is what makes the builds of all the packages, besides the upstream packages and the packages: the SHA-256
of the JSON, keys sorted, of an array of:

1. **The format**: `FORMAT`, the version of how xcraft gives the builds what their keys cover, besides their scripts,
   like the build trees: changed with it, to build them all again.
2. **The image and the scripts of the builds**: `recipe_key()`, the SHA-256 of the concatenation of the template of the
   repository of our builds, `REPO_FILE`, and of `Containerfile` and `Containerfile.root`, of the build environment and
   of its root, `rpmbuild`, `macros.archives`, `archives.lua`, `build.sh`, `chroot.py`, `record.py`, `made.py` and
   `rpmdeps.py`, of `xcraft/buildenv/scripts/`. A change of them which makes the same packages, like a fix of how a
   build fails, or of a comment, maps its hash to the earliest one making the same packages, in `_SAME_BUILDS`, to keep
   the builds.
3. The packages of the root of the image, where the builds run: `packages` of `xcraft.toml`, sorted. Not the base
   image, nor the packages of the image around the root, the tools of xcraft, like dnf or Python, which make nothing of
   the builds.
4. `macros` of `xcraft.toml`: the RPM macros of the builds, and those they undefine.
5. `macro_files` of `xcraft.toml`, only when there are some: an object of their texts by path when they are listed in
   the order of their paths, or else an array of `[path, text]`, in their order.
6. `release_suffixes` of `xcraft.toml`.
7. `extra_upstream` of `xcraft.toml`: the URLs of the extra upstream RPMs, and their SHA-256, which the builds check.
8. The repositories of `xcraft.toml`, all of them, whatever their architectures: their settings, as in `xcraft.toml`,
   but `source_baseurl`, where publishing gets their source packages from, and `fingerprints`, of the keys checking
   their signatures.

The image has the macros, the repositories and the packages in an order of its own, by name, which their order in
`xcraft.toml` does not change, like the recipe. But the order of `macro_files` does: the last file defining a macro
wins.

The versions of the upstream packages of the root are not in the recipe, but in [the lock](#the-lock). See
`buildkey.recipe()` and `buildkey.recipe_key()`.

## The lock

For each architecture, what `xcraft.lock`, and `xcraft.builds` for what the builds recorded, have for the package, an
array of:

1. **The root**: the upstream binary packages of the root of the image of the architecture, where the builds run, by
   name, each as its pin in the lock.
2. **The build root**: the upstream binary packages of its build root, but those of the root, by name, each as its
   pin in the lock.
3. **Its dynamic BuildRequires**, those its `%generate_buildrequires` asks for, as recorded by its builds.
4. **What rpm generated** for the binary packages of the packages it is built against, directly or not, on that
   architecture: by binary package, an array of the requirements they resolve to, and of their capabilities our specs
   require, as `xcraft.builds` has them: without those the specs declare, and with `%{evr}` and `%{version}`, which
   the build IDs of these packages cover. They are what the build root is resolved from, with the BuildRequires of
   the spec, which the package directory covers.

The pin of a binary package is an array of its epoch-version-release, its architecture, the SHA-256 of its RPM, and the
name of its source package: the RPM the builds get, whatever the repositories have now. For `xcraft reuse
--built-against`, the pins of the binary packages of the source packages it ignores the updates of are only their
architectures and their source packages: their names stay in the root and the build root, so an update adding or
removing a binary package is not reused.

The root and the build roots are resolved from the specs and the lock by dnf, for each architecture, on any
machine, and pinned in the lock, see `resolution.prepare()`: the key covers what the build environment installs,
without resolving anything. A pin stays until `xcraft lock --update` pins it again, even when the repositories publish
other contents for it: a build then fails, rather than getting another RPM. A resolution of another version or
architecture of a pinned package fails too, rather than pinning it. See `buildkey.lock_inputs()`, and the format of
the lock, `lock.FORMAT`.

The image and the build roots get the pinned packages only: they install from a repository of the pinned RPMs of
their architecture, and nothing else upstream, see `xcraft.buildenv.pinned`. Each RPM is downloaded once, into a store
of the machine the projects share, kept there only when it has the SHA-256 of its pin, and checked again before a
repository of it is used, by each command: one damaged in the store is downloaded again. A dynamic BuildRequires not
pinned yet is not installed: the build records it, it is pinned, and the package built again. The packages the base
image has already, in their pinned versions, are not installed again: they are those of its digest. What the builds
installed is checked against the pins too, by name, version and architecture, as the database of rpm has them, see
`checks.record_build()`. The image has its pins before installing them, so other pins build another image, rather than
taking a layer of the cache of podman.

## The dependencies

The packages of ours a package is built against are those whose binary packages its build root installs: those of its
BuildRequires, of its dynamic BuildRequires, and what they require, see `xcraft.buildenv.graph.build_deps()`, and those
replacing upstream packages of the image, of their names, like `kernel-headers`, or obsoleting them, like
`xcp-ng-release` `almalinux-release`, in all the builds but those of the packages they need. The build key of a package
covers their build IDs, with theirs, so a change of a package changes the keys of all the packages built against it,
directly or not.

The dependencies are those of all the architectures: a package built against another one on one architecture only,
with `%ifarch`, has it as a dependency on all of them, for the same key everywhere.

All the inputs of the keys are read once, from one read of the lock: the dependencies come from the specs parsed for
each architecture, with what that lock recorded, rather than from what the project computed before, maybe with
another lock, and nothing is read after, from the project or the files. A lock of another commit gives its own
dependencies and image, like for `xcraft reuse`. See `buildkey.Inputs`, with `buildkey.Platform`.

The specs are parsed in the build environment image of the machine running xcraft, see `xcraft.packaging.specs`: the
keys of a lock of another commit take them as parsed now, not as they were then, in its image. A spec whose meaning
depends on the image, like on its macros, may then have another one.

## Cycles

Packages depending on each other, like a compiler and its runtime, are the strongly connected components of the
graph of the dependencies. The packages of a component have the same `<inputs>`, those of all of them, and their keys
differ only by their names: a change to one of them changes all their keys. They cannot be built, though: the build
order refuses a cycle on an architecture, see `xcraft.buildenv.graph.build_order()`, which must be broken first. The
components are computed in the order of the dependencies, each after those it depends on, see
`xcraft.buildenv.graph.components()`.

## Reuses

A build ID can accept another key: `<number> <key> accepts <other key> (<how>)`, chosen with `xcraft reuse`, `manual`,
or found by a build making the build of the main branch again, the same, `identical`, see
[Reusing builds](builds.md#reusing-builds). A reuse recorded before how it was is `manual`. A package whose key is the
accepted one keeps the build ID, and its build: the build of the main branch, made from other inputs, stands for the
current ones, by a human decision recorded in the commit, or as made the same. The packages built against it have the
build ID, with the key of the build, in their inputs, so they keep their builds too, unless they changed otherwise.

`xcraft reuse --built-against <upstream package>` selects the packages whose only changes are updates of that package:
it compares what the lock has for them, [as in their keys](#the-lock), with the versions of that package left out, in
the current lock and in the one of the main branch.

## The cache key

A build is cached, in `.xcraft/cache/builds/<fingerprint>/<arch>/<package>/<cache key>/`, and in the remote storage, in
`.xcraft/builds/<fingerprint>/<arch>/<package>/<cache key>/`, by the key signing it, under its cache key: its build key,
then its release suffix, `%autorev`, which its spec puts at the start of `%dist`:

- `+b<number>`, for a final build, the build of the main branch, made by CI;
- `+b<number>~<counter>.<ID>`, for a development build, of a package whose build ID is not the one of the main branch
  where the current branch forks from it, see `xcraft.builds.devbuilds`.

The cache key of a development build, or of a build against development builds, has another hash than its build key:
the SHA-256, in hexadecimal, of `<hash> \0 <package name>`, where `<hash>` is the SHA-256, in hexadecimal, of the JSON
of an array of:

1. for each package of its component, sorted by name, an array of its build key and its development suffix, like
   `~1.dev`, or an empty string;
2. the cache keys of the packages it is built against on any architecture, like for the build key, out of its
   component, sorted by name: the same on all the architectures.

A build is against development builds when a package it is built against does not have the cache key of its final
build, `<build key>+b<number>`, even with a final suffix, like a final build against a development build. A
development build depends on the development builds it is built against, which the build keys do not cover. A reused
build keeps its build key, as the build of the main branch. See `buildkey.development_key()`, and
`xcraft.builds.cache.cache_keys()`, which chooses between both.

## What the keys do not cover

On purpose:

- **The architecture**: the builds of the architectures have the same keys, and are cached by architecture.
- **Its own build number**: the key decides it, see `xcraft/builds/buildid.py`.
- **What its build records**: what rpm generated for its own binary packages, which the keys of the packages built
  against it cover.
- **The compiler caches**: a build with or without one makes the same packages.
- **The remote storage, the signing keys, the publication settings**: they do not change the builds.
- **The version of xcraft**, but the scripts of the builds: a change of how xcraft computes what the builds get changes
  what the keys cover, which this document specifies.

Assumed, rather than covered:

- **The pinned RPMs stay available**: the repositories may remove them, which fails the builds then, rather than
  getting other ones.

What rpm generated for a build is recorded again when what it resolves to may change: the locked versions, the
requirements and the binary packages of our specs and their capabilities, the packages of the image, and the extra
upstream packages, and the builds of ours there, see `checks.record_rpm_deps()`. It is pushed with the build, and
fetched with it: a machine with the same builds of ours there as the one which recorded it does not resolve it again,
like a new checkout once it fetched all those of the main branch, after CI rebuilt all of them. The builds fetched are
recorded together, before a build that may need them, or once all are fetched, rather than after each one, with only
some of ours there. What a build kept is used, rather than resolved again, while all of these are the same as when it
was resolved:

- the base context: the lock, the repositories and the rest of what it is resolved with, but the builds of ours;
- the names of the packages of ours with builds there, which may provide what it requires;
- the builds of ours its requirements resolved to.

So a new build of a package of ours resolves again only the records whose requirements resolved to it. A build of
ours starting to provide something a requirement resolved to upstream is not noticed. Before the builds, the records
the cached builds kept are restored as they are, without resolving them again, while the base context is the same,
for the build keys: only the builds without a record, or with packages unresolved, are resolved. The builds record
them all again after. But the packages unresolved only for capabilities of packages of ours without builds, which the
record keeps, are resolved again only once one of those is built, or the record no longer holds: resolving them
before fails the same way.

Until then, the lock keeps what they recorded before, which may be out of date: CI has all the builds, and fails when
it changed. So `xcraft build` warns about the binary packages of its run that wait, by package, with the builds
missing, and gives the commands checking them: fetching the builds missing among the packages of ours they require,
directly or not, when there is a remote storage and they are not development builds, building the others, then the
packages waiting, which the build resolves again. When the builds they waited for are there since, like fetched, it
says to build them again.
`xcraft build --ids`, which the hooks run before a push, compares what the cached builds kept with the lock, when it
still holds, as `record_rpm_deps()` would record it, and warns when they differ: the lock is then out of date for
certain, like after restoring an older one. It first resolves again the builds waiting for builds there since, like
fetched ones, as `xcraft build` does. It then warns the same as `xcraft build` about the builds still waiting. It hints
at the packages whose directories the branch changed, new ones too, without builds there, whose dependencies only their
builds find. It leaves the others whose build IDs changed without builds to CI, unnamed.

## Checking a key

`xcraft status --inputs <package>...` shows, as JSON, for each package, its key, its build ID, and the `<inputs>` of
its key, as hashed:

```text
xcraft status trivial --inputs
{
 "trivial": {
  "build ID": "1 3f1c…e2a0",
  "inputs": {"trivial": ["<directory>", "<recipe>", {"aarch64": [...], "x86_64_v2": [...]}, []]},
  "key": "3f1c…e2a0"
 }
}
```

Anyone can check a key against this specification, with nothing but the inputs shown:

```text
python3 -c 'import hashlib, json, sys; shown = json.load(sys.stdin)["trivial"]
print(hashlib.sha256(f"{json.dumps(shown["inputs"], sort_keys=True)}\0trivial".encode()).hexdigest())'
```

And two keys that differ, of two checkouts or commits, show which input does, compared.
