# Design: remote builders

Status: implemented for `xcraft build`, in `xcraft/machines/builders.py`: the builder of the architecture of the
command. To do: the final builds, and the builds of several architectures at the same time.

## The problem

A machine builds natively for its own architecture only: another one is built under emulation, with podman and
qemu-user-static (see [How it works](how-it-works.md)). That is fine for the small packages, but slow for the large
ones, like the kernel, xen or xapi, and their builds keep the network, which qemu-user cannot isolate. So a developer
on x86_64 cannot try a change of a large package on aarch64, or of its dependencies, in a reasonable time: only the CI
builds them natively, once the change is pushed, for the final builds only. And a slow machine, like a laptop,
takes long to build the large packages of its own architecture too.

## Goals

- Build the packages of an architecture on a remote host of that architecture, natively, from the checkout as it is,
  uncommitted changes included, like the local builds: another architecture than the local one, rather than under
  emulation, or the local one, on a faster machine.
- The same builds as local ones: the same keys, numbers and development build suffixes, cached locally once made, for
  `xcraft repo`, `publish`, `iso` and `boot` to use them as if they were built locally.
- The remote host keeps its caches between the builds: compiler and dune caches, images, pinned packages.
- Nothing to do on the remote host but having podman, uv and an SSH access.

## Why it works

The build keys do not depend on the machine, its path, nor the architecture (see [build keys](build-keys.md)): a build
of aarch64 made on an aarch64 host has the key and the number the emulated one would have had. Their inputs are the
files of the checkout, the locks and `xcraft.builds`, and the recipe of the version of xcraft. So a copy of them on the
remote host, with the same xcraft, builds the same packages.

## Not podman remote

`podman --remote`, over SSH, runs the containers on the remote host, but the builds bind mount local paths: the
package directory, the source cache, the repositories of the pinned packages and of our builds, the compiler and dune
caches, the build trees. On a remote podman, they are the paths of the remote host. Every mount would need a copy,
through all the code running containers. Running xcraft itself on the remote host keeps the builds as they are.

## Running xcraft on the remote host

The builders are the developer's machines, not the project's: they are configured out of the checkout, never in
`xcraft.toml`, in the configuration of the user, `$XDG_CONFIG_HOME/xcraft/config.toml`, `~/.config/xcraft/` by
default, for all their checkouts:

```toml
[builders]
aarch64 = "ssh://builder@arm64.example"
x86_64_v2 = "ssh://builder@x86.example"
```

`$XCRAFT_BUILDERS`, like `aarch64=ssh://arm64.example,x86_64_v2=`, overrides it, an empty host for none, like in a
script or for one command. Each gives a host by architecture, as given to ssh, or as `ssh://[user@]host[:port]`, like
`xcraft repo --host`. The builds of that architecture are then made on it: those of another architecture than the
local one, rather than under emulation, and those of the local one, like from a laptop to a faster machine.
`xcraft build` builds the architecture of the command, `--arch`, or the host's, on its builder, if any, or locally
with `--local`, under emulation for another architecture. The builder itself always builds with `--local`: a builder
whose configuration names a builder, or itself, would otherwise call it again, without end.

The configuration of the user is a file of its own, for what is the developer's, like the builders: not to mix with
`xcraft.toml`, the project's, nor with the state of the checkout, `.xcraft/`, which `xcraft clean` cleans. A
configuration of the checkout, ignored by git, would serve the settings differing between checkouts of one developer,
which the builders do not.

Through one SSH connection, with its control socket, like `xcraft repo --host`:

0. **The builder.** Before copying anything, xcraft checks that the host has podman, gpg, git, rsync, flock and uv,
   and that its podman is rootless, as xcraft runs it, failing with what it lacks otherwise. git above all: without
   it, the copy would have nothing to number its builds against, which would be final ones rather than development
   ones, silently, under the keys the builder gives. gpg would fail only once built, when signing.
1. **The checkout.** The working tree is copied with rsync, in `~/.cache/xcraft/builders/<project id>/` on the host:
   the files git has, and the untracked ones not ignored, which the keys cover, with `--delete`, and by their contents,
   `--checksum`, but not `.xcraft/`.
   The project ID tells apart the checkouts of a developer, and the user those of the developers sharing a host.
2. **The state.** `.xcraft/dev-builds.json`, the counters of the development builds, for the same suffixes, and the
   developer's key, see [Signing](#signing). The locks and `xcraft.builds` are in the working tree.
3. **xcraft.** The host runs the same xcraft as the checkout: `uv tool run --from <the same source>`, its version, or
   the commit of its git repository, or, for a development version, a wheel of the local one, built and copied to the
   host when it changed; or the command of `$XCRAFT_BUILDER_XCRAFT`, for an xcraft installed there otherwise. Before
   building, both compare the hash of the recipe, `buildkey.recipe()`, which the hidden `xcraft keys --recipe` gives
   there: another xcraft would make builds of other keys, which fails the command.
4. **The development builds.** Those here of the keys the packages have there, which `xcraft keys --dev <ident>`
   gives, that the host lacks, like those of the dependencies built here, or brought back from it before its caches
   were cleaned, are sent to it: the remote storage never has them, and the host would make them again. So are the
   source archives of the packages it lacks that the remote storage does not have either, like those imported here,
   from git LFS, not pushed yet, which it could not download. They go to `.xcraft/cache/incoming/<cache>/`, then into
   their cache once all came, as a directory there is a finished build, or an archive of its SHA-256.
5. **The build.** `xcraft build --arch aarch64 <packages> --dev <ident> --local`, with the options of the command,
   over SSH, its output streamed, with `XCRAFT_PROJECT` set, and `XCRAFT_DEV_COUNTER`, when it is set here. The copy
   has the `xcraft.toml` declaring the line the builds are numbered on.
   The host fetches what it needs as any checkout: the source archives, the final builds of the dependencies and the
   resolutions from the remote storage, its credentials not needed for that; the compiler caches too. It keeps its
   caches: the next build of the kernel finds its objects.
6. **The results.** The build trees of aarch64, in `.xcraft/cache/builds/<fingerprint>/aarch64/`, are copied back
   with rsync, those missing here, or made here without their tests, into the cache once all came, with the logs of the builds, `.xcraft/dev-builds.json`, the lock and `xcraft.builds`, with what the builds
   pinned and recorded, see [Recording](#recording). `xcraft keys` gives the cache keys of the builds there, which the local side
   checks came back: without preparing the project, nor building the image of the host, which a slow machine would
   take long to. The local commands find the builds in the cache, under their keys.

A build failing on the host fails the local command, with its log copied back too, for `xcraft log`.

## Signing

The builds are cached by the key signing them, `cache/builds/<fingerprint>/`, and the local commands trust their own
key, or the developer's. Two ways:

- **The developer's key on the host.** The key of development builds, made by `xcraft key create`, has no
  passphrase, and signs nothing but development builds: copied to the host, in the state of the remote checkout, the
  builds come back signed by it, as if made locally. The host must be trusted with it, like a test host.
- **Signed again once back.** The host signs with a key of its own, and the local side signs the builds again with
  the developer's key, as `signed_build()` does for the builds of another key. The host never gets the key, but each
  build is copied and signed again.

The first one is simpler, and the key of development builds is not a release key: it is the one taken, the second one
left for later, for hosts shared more widely, if needed.

## Recording

A build may record what it found in `xcraft.builds`, like the requirements rpm generated, which can change the keys of
the packages built against it. The host writes them in its copy of `xcraft.builds`; the local side takes the entries
of the architecture of the host back: its `xcraft.builds` replaces the local one, which the project,
held exclusively during the whole build, keeps from changing meanwhile. With `--locked`, the builder fails when it would change.

## Concurrency and cleanup

- A command building on a host, or with a shell there, holds a lock there, `<project id>.lock` next to the remote
  checkout, with flock, from the copy of the checkout to that of the results back: two commands of the same checkout
  run there one at a time, those of other checkouts or developers at the same time.
  Locally, it holds the project exclusively, as the local builds do.
- The images, the pinned packages and the dnf caches of the host are shared by its checkouts, as on any machine.
- `xcraft clean` cleans the copies of the checkout on the builders too, unless `--local`, with the same options, by
  xcraft clean run there, like the builds: with `--shared`, the images and repositories of the builders too. `xcraft clean`
  on the host itself works as usual.
- Copying the checkout and xcraft needs some room, which a full disk doesn't have. With less than 256 MiB free,
  `xcraft clean` first makes room with a shell script which only removes files: the RPMs dnf downloaded, then the build
  trees and compiler caches of the copy, the least recently used first, whatever their age, until there is enough. It
  tells what it removed. A dry run removes nothing, so it fails there.

## Security

- The host gets the checkout as it is, uncommitted changes included: under embargo, it must be one of the private
  hosts, see [the embargo design](embargo-design.md).
- It gets the developer's key of development builds, with the first way of signing.
- It never gets S3 credentials: it pushes nothing, the results come back over SSH.

## What it is not

- **Not CI.** The final builds of the main branch are still made by CI, natively, and pushed to the remote storage:
  the remote builders are for the development builds of a developer, and their final builds, like the local ones.
- **Not a pool.** One host by architecture: no scheduling between several hosts, nor between the local machine and
  its builder, but by the open question below.
- **Not through the remote storage.** The development builds are never pushed, so they come back over SSH.

## The changes

| Change | Where | Status |
|---|---|---|
| The configuration of the user, `[builders]`, `$XCRAFT_BUILDERS`, `--local` | `machines/builders.py`, `commands/build.py` | done |
| The copy of the checkout and its state, the run over SSH, the copy of the results | `machines/builders.py`, new | done |
| The same xcraft on the host, by its recipe, and its builds checked once back, by the keys it gives | `machines/builders.py`, `commands/build.py` | done |
| The developer's key copied | `machines/builders.py` | done |
| `xcraft.builds` taken back | `machines/builders.py` | done |
| The development builds and the source archives here the host lacks, not in the remote storage, sent to it | `machines/builders.py` | done |
| The SSH helpers of `xcraft repo --host` shared | `machines/hosts.py`, new | done |
| The lock of the remote checkout | `machines/builders.py` | done |
| `xcraft status` showing the builds running on the builder, from their markers there, read by `flock` over SSH, and those it made, not back yet, by their directories: neither a copy, which would change the checkout under the build, nor xcraft, which would wait for the lock the build holds | `machines/builders.py`, `commands/status.py` | done |
| `xcraft clean`, on the builders too | `commands/clean.py` | done |
| `xcraft doctor` checking the builders, and provisioning them with `--fix`, from an SSH account with sudo | `commands/doctor.py`, `machines/builders.py` | done |
| The final builds, with `--final` or `--key`, refused on a builder for now | `commands/build.py` | to do |
| `xcraft iso` and `xcraft boot` making the ISO on the builder, unless `--local` | `machines/builders.py`, `commands/iso.py` | done |

## Decisions

- **Signing:** the developer's key is copied to the host, see [Signing](#signing); the builds signed again once back
  are for later, if hosts get shared more widely.
- **The commands:** `xcraft build`, and `xcraft iso` and `xcraft boot` for their ISO. `xcraft repo` and `publish`
  build first, and could use the builders the same way, but may not need to: a developer builds, then uses the
  builds, which are in the cache. The ISO is different: making it runs the scriptlets of its packages, which run
  emulated on another architecture, like the SELinux policy rebuilt by `semodule`, minutes on x86_64 for an aarch64
  ISO. Unless cached here or in the remote storage, its own or the one CI published, it is made on the builder, with
  `xcraft iso --local` there, and comes back with the lock, which it may pin the ISO's packages in, and the builds
  it made; its keys are computed here then, the one made and those CI published, which the builder may take rather
  than make it, and the first ISO of them in the builder's cache copied back. Of the developer's key only, like the
  builds.
- **xcraft under development:** a wheel of the local one, built and copied to the host when it changed; also for
  one installed from a commit of a local git repository, like `uv tool run --from git+file://...`, which the host
  cannot reach: a wheel of that commit, from `git archive`.
- **The small packages:** all the packages of the builder's architecture are built on it, without a threshold
  keeping the small ones local: once measured, a native build on an arm64 builder is much faster than the same one
  under emulation, even with the copies to the host and back.
