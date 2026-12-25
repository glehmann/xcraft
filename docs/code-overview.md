# Concepts and code map

xcraft builds an RPM distribution from a separate packaging project, such as xcp-ng-dist. Python on the host
coordinates Git, caches, storage, and containers; RPM and DNF run inside containers. Start with the command you
want to change in `xcraft/commands/`, then follow its calls into the modules below.

## Code structure

xcraft follows a pipeline: a packaging project is built in a controlled environment, its builds are kept in a shared
storage, and they become a published distribution, which runs on machines. `xcraft/` has a package for each step, in
layers: a package imports only from the packages below it, and from the core modules, never from above. A change to a
layer can then only break the layers above it, and each layer can be read without those above.

```
machines/       where xcraft runs and what it reaches: builders, VMs, test hosts
distribution/   what we deliver: snapshots, their repositories and ISOs, pushes to the storage
builds/         how our packages are built: their identity, scheduling, checks and cache
packaging/      what we build: specs, sources, patches, releases, imports, linked source trees
buildenv/       what we build against: the upstream lock, the image, the build roots, the containers
storage/        where everything is shared and trusted: the remote storage and its signed trees
core            project.py, packages.py, process.py, display.py, signing.py, branches.py, timings.py
```

- `storage/` is the remote storage, knowing nothing of what it holds: `remote.py`, its transport by HTTP and S3, and
  the choice of the storages a command reads and writes, only the private one on an embargo branch; `trees.py`, the
  signed trees, directories whose manifest a trusted key signs; `pages.py`, the pages of its directories.
- `buildenv/` is what every build runs in and against. The upstream packages are pinned in the lock, `lock.py`, by their
  resolution in the image and the build roots, `resolution.py`, with what the builds found, `buildlock.py`, and the
  dependencies between the packages, `graph.py`; the pins are kept in a store, `pinned.py`, and copied to the storage,
  `upstream_copy.py`, with the base image, `image_copy.py`; the containers run with podman, `container.py`, from local
  repositories, `localrepo.py`, `repodata.py`, on a host checked by `host.py`, and sign or check RPMs, `rpmsign.py`.
  `buildenv/scripts/` holds the files of the image and the scripts run in the containers, mounted there as `/xcraft`.
- `packaging/` is what we build: the specs, parsed in the build environment, `specs.py`, their source archives,
  `sources.py`, patches, `patchset.py`, versions and releases, `release.py`, imported histories, `importer.py`, and
  the source trees packages are linked to, `links.py`.
- `builds/` is how our packages are built: the identity of a build, `buildkey.py`, `buildid.py`, and of the
  development builds, with their repositories, `devbuilds.py`, its scheduling, `scheduler.py`, its build tree,
  `rpmbuild.py`, its checks, and whether two builds are the same, `checks.py`, `lint.py`, its cache, `cache.py`,
  `ccache.py`, what a running build tells the other commands, `progress.py`, its reproduction, `reproduce.py`, and the
  removal of what xcraft caches, `clean.py`. `editors.py` is the language server of the specs for the editors.
- `distribution/` is what we deliver: the snapshots, `publish.py`, the upstream packages signed again for those of
  final mode, `upstream_signed.py`, their upload, `upload.py`, contents, metalinks and mirrors, `contents.py`,
  `metalink.py`, `mirror.py`, the ISOs, `iso.py`, what is pushed to the storage and pruned from it, `pushing.py`,
  `prune.py`, the checks of what it has, `verify.py`, and the commits the releases were made from, `released.py`.
- `machines/` is where xcraft runs and what it reaches: the builders, which run the commands of every layer below on a
  remote host, `builders.py`, the local VMs, `vm.py`, and the test hosts, `hosts.py`.
- The core modules are those every layer uses: the project, `project.py`, and its packages, `packages.py`, the
  processes, `process.py`, the terminal, `display.py`, the GPG keys, `signing.py`, the branches of the checkout,
  `branches.py`, and the durations of the steps of the commands, `timings.py`.

Above the layers, `commands/` is the command line, a module by command, which parses the options, calls the layers
and shows the outcome, without rules of its own; `__main__.py` registers them. `rpmlint/` holds the checks xcraft adds
to rpmlint.

One core module imports from the layers: the properties of `Project`, like `packages` and `deps`, read the specs and
the locks there, within functions, as the one object all the commands share.

## Core concepts

- A **project** is a directory with `xcraft.toml`. `project.py` defines configuration, discovery, platform views,
  paths, and the exclusive hold of the project. Package directories live under configured repositories, such as
  `base/xen/`. Generated state, logs, and caches live under `.xcraft/`.
- A **package** is a source package defined by a spec; it can produce several binary RPMs. `packages.py` defines
  `Package` and `Binary`. `packaging/specs.py` parses specs using RPM in the build environment. Source archives are
  listed by checksum in each package's `sources` manifest and stored separately by `packaging/sources.py`.
- The **upstream lock**, `xcraft.lock`, pins upstream source versions and architecture-specific binary packages,
  including their checksums. It records what the image, build roots, published repositories, and ISO tools need.
  `buildenv/lock.py` owns its model and persistence; `buildenv/resolution.py` coordinates DNF resolution and lock
  preparation.
- The **build lock**, `xcraft.builds`, records build IDs and facts discovered while building: dynamic
  BuildRequires and generated binary requirements/provides. `buildenv/buildlock.py` owns this file. These findings feed
  back into dependency resolution.
- A **build key** identifies build inputs across configured architectures. `builds/buildkey.py` computes it from
  package contents, the recipe, locks, and dependency build IDs. `builds/buildid.py` assigns build numbers and handles
  accepted reuse, against the official branch the current one forks from, which `branches.py` tells;
  `builds/devbuilds.py` adds development-build identities, and makes their repositories. `builds/cache.py` locates
  cached outputs using keys that also account for release suffixes.
- A **snapshot** contains distribution repositories, with optional build repositories and installer ISOs.
  `distribution/publish.py` assembles repositories; `distribution/upload.py` publishes or republishes snapshots in
  remote storage. Package signatures protect whoever installs the distribution; signed tree manifests protect what
  xcraft reads back from the remote storage, like the builds CI pushed. See `signing.py` and `storage/trees.py`.

## Vocabulary

Each word has one meaning in the code, the docs and the CLI:

- **Reuse**: a package's build ID accepts an existing build, made the same, rather than taking a new build number,
  see `buildid.reuse()` and `xcraft reuse`. A snapshot made of packages the storage has gets them by **copies** in the
  storage, and the latest snapshot is **republished**: neither is a reuse.
- **Stored**: in a remote storage, like `publish.StoredFile`. The RPMs of the pins on this machine are in the **pin
  store**, see `pinned.pinned_rpm()`.
- **Lock**: a file, the upstream lock, `xcraft.lock`, or the build lock, `xcraft.builds`; **the locks** are both.
  `Project.exclusive()` holds the project for one command at a time.
- **Checkout**: the working tree of the project as it is now. `publish.CheckoutState` is what a snapshot is made of
  in it; a **worktree**, `contents.worktree()`, is one of another revision.
- **Key**: the **build key**, of the inputs of a build, the same on all the architectures; the **cache key**, the
  build key with the release suffix, which the caches and the storages have the builds by, see `cache.cache_keys()`;
  the keys of the snapshots and of the ISOs. A GPG key is a **signing key**, or a signer; those a storage trusts are
  its `trusted_keys`.
- **Tree**: the **build tree** of a package, where rpmbuild runs, in `.xcraft/build/`; a **signed tree** of a storage,
  a directory with its signed manifest, see `storage/trees.py`; the **source tree** a package is linked to, see
  `packaging/links.py`.
- **Builder**: a remote host building for an architecture, see `machines/builders.py`. The scheduling of the builds is
  `builds/scheduler.py`.
- **Storage**: a `[remote.<name>]` of `xcraft.toml`, by its `StorageName`, like main, dev or private, each an S3
  bucket, of the class `Remote`, in `project.py`, which `storage/remote.py` reads and writes: the main, dev or private
  **bucket** name the storage too.
- **Development build**: a build with the suffix `~<counter>.<ident>`, of the identifier `ident`, from `--dev` or
  `$XCRAFT_DEV`, see `cache.is_dev_build()`; the others are **final builds**, which a package linked to its source
  tree, by `xcraft link`, never has.

## Follow a build

1. `__main__.py` registers Typer commands. `commands/__init__.py::unprepared_project()` discovers a project without
   preparing metadata; `prepared_project()` also calls `resolution.prepare()`. Directory-only commands can avoid
   container work.
2. Preparation resolves upstream packages and records the lock. `buildenv/graph.py` computes dependencies among project
   packages, including runtime dependencies of the binaries installed into build roots, and our packages replacing
   upstream ones of the image or of a build root, of their names, like `kernel-headers`, or obsoleting them, like
   `xcp-ng-release` `almalinux-release`, for the builds installing them.
3. `builds/scheduler.py::build()` selects an order and runs `_Run`, which coordinates the cached builds, remote fetches,
   execution, and results. `builds/rpmbuild.py` stages inputs and invokes the build; `buildenv/container.py` owns image
   construction and runs. `builds/progress.py` marks the package being built and those still to build, which
   `xcraft status` and `xcraft log` read.
4. `builds/checks.py` validates outputs and records findings. Changed findings can refresh dependencies and keys and
   cause bounded replanning. Source-directory hashes stay fixed for the run; edits during execution fail the build.

`Project.parsed` caches specs by platform, shared across platform views. `Project.packages` enriches them with build
findings; `spec_deps` and `deps` cache dependency maps. These properties can perform I/O. See
[During a command](lock-design.md#during-a-command) for what stays fixed during a command, what is computed again
after the locks change, and where the caches are cleared, before changing this lifecycle, especially inside `_Run`.

## Where to implement a feature

Paths below are relative to `xcraft/`.

| Feature | Start here |
| --- | --- |
| CLI option, selection, reporting | Matching `commands/*.py`; registration in `__main__.py`; output helpers in `display.py` |
| Project setting or architecture selection | `project.py`; consumers of `Config` and platform views |
| Package metadata or spec parsing | `packages.py`, `packaging/specs.py`, `buildenv/scripts/parse.py` |
| Dependency rules, upstream versions, pins | `buildenv/graph.py`, `buildenv/resolution.py`, `buildenv/lock.py`, `buildenv/pinned.py`, `buildenv/upstream.py`, `commands/lock.py`; DNF logic in `buildenv/scripts/`, `resolve.py` and `requires.py` |
| Build identity, invalidation, reuse | `builds/buildkey.py`, `builds/buildid.py`, `branches.py`, `builds/devbuilds.py`, `builds/cache.py`, `commands/reuse.py` |
| Build scheduling, execution, validation | `builds/scheduler.py`, `builds/progress.py`, `builds/rpmbuild.py`, `builds/checks.py`, `builds/lint.py`, `buildenv/container.py`; in `buildenv/scripts/`, `build.sh` and the recording scripts `record.py`, `made.py`, `rpmdeps.py` |
| Source downloads, imports, version bumps, patches | `packaging/sources.py`, `packaging/importer.py`, `commands/bump.py`, `packaging/release.py`, `packaging/patchset.py` |
| Local RPM repositories or metadata | `buildenv/localrepo.py`, `buildenv/repodata.py`, `builds/devbuilds.py`, `commands/repo.py` |
| Snapshot assembly or publication | `distribution/publish.py` and `_Assembler`, `distribution/upload.py` and `Uploader`, with the snapshot files like the .repo ones; orchestration in `commands/publish.py`, its ISOs in `iso.pushed_snapshot_isos()` and `iso.check_emulated_isos()` |
| Remote transfers, verified trees, upstream mirror | `storage/remote.py`, `storage/trees.py`, `buildenv/upstream_copy.py`, `distribution/pushing.py`, `commands/push.py`; directory HTML in `storage/pages.py` |
| Signing or compiler-cache sharing | `signing.py`, `buildenv/rpmsign.py`, `builds/ccache.py` |
| Installer images or local VMs | `distribution/iso.py`, `buildenv/scripts/iso.py`, `machines/vm.py`, `commands/boot.py` |
| Host prerequisites, subprocesses, cleanup | `buildenv/host.py`, `process.py`, `builds/clean.py` |

`buildenv/scripts/` contains scripts executed inside containers, with the container's RPM/DNF Python libraries. Do not
assume host dependencies are installed there. Resolve foreign architectures natively with `run_natively()` or
`run_dnf()`; emulate only operations that require target execution. Run architecture-independent tools on the
host platform through `project.on_host()`.

## Before changing behavior

Read [build keys](build-keys.md) for identity changes, with [identical rebuilds](identical-rebuilds-design.md) for
reuse, and [lock design](lock-design.md) for preparation and findings. For storage changes, read
[remote storage security](remote-storage-security-design.md), [upstream mirroring](upstream-mirror-design.md) and
[compiler cache syncing](ccache-sync-design.md), and for publishing, [the layout of the published
repositories](publishing-layout-design.md). For CI, read [pull request CI](pr-ci-design.md),
[CI secrets](ci-secret-management-design.md), [rebuild releases](rebuild-release-workflow-design.md) and
[security fixes under embargo](embargo-design.md). Preserve
`--locked`, checksum/signature checks, and existing lock boundaries. The files of
`buildkey.SCRIPTS`, like the Containerfiles, `build.sh` and `record.py` of `buildenv/scripts/`, are in
[the recipe](build-keys.md#the-recipe) of every build key, so changing them normally builds every package again. When
a change makes the same packages, `buildkey._SAME_BUILDS` can map its hash to the earlier one, to keep the builds.

Tests use `tests/project/` and toy upstream packages, built once from the specs of `tests/upstream/` into
`tests/upstream/repos/`. The checked-in project has no prepared lock;
`tests/conftest.py::build_environment` prepares a template with containers. Extend the matching `tests/test_*.py`
using real packages where possible. See [Development](development.md) for checks and test commands, and
follow `AGENTS.md` for formatting, typing, and test constraints.
