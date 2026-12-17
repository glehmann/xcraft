# xcraft

xcraft builds, tests and publishes the [XCP-ng](https://xcp-ng.org/) distribution. Developers and CI use the same
commands to try a patch on a test host, boot a new installer or publish signed RPM repositories and ISOs.

The packaging lives in a separate project, `xcp-ng-dist`. Change `xcp-python-libs` there and xcraft knows to rebuild
`host-installer` against it. For the rest of the ISO, it can fetch matching builds from CI.

## Packaging and builds

- [Packaging](docs/import.md). Import packages with their Git history or from source RPMs. Turn a branch into a
  patch series, update the spec and changelog, and resolve conflicts when merging upstream changes.
- [Dependencies](docs/dependencies.md). Resolve build dependencies for all architectures on one machine. Trace which
  packages build against a library and preview what an update would rebuild.
- [Builds](docs/builds.md). Build independent packages in parallel. When the build key and release suffix match, xcraft
  uses the RPMs from the local cache or CI as they are, without rebuilding them.
- [Remote builders](docs/builds.md#remote-builders). Build on native hardware over SSH. For example, start an Arm build
  from an x86 laptop. xcraft sends your uncommitted changes and brings back the RPMs and logs.

The project pins the base image by digest. Each build runs in a fresh Podman container without access to the network
or the signing key. The project's own RPMs take precedence over upstream packages. Two files in Git let developers and
CI agree on what to build:

- `xcraft.lock` pins AlmaLinux 10 and EPEL packages by SHA-256 across architectures until you update the lock.
- `xcraft.builds` records each package's build number, its [build key](docs/builds.md#build-keys) and the dependencies
  discovered at build time. The build key is a SHA-256 hash of all the build inputs. RPM upgrades development
  builds in order, for example `+b42~1.dev`, `+b42~2.dev`, then the final `+b42`.

## Development and testing

- [Local development](docs/iterating.md). Link a package to your working tree and build edits without making patches.
  Open a shell in the build tree to debug a failure, or upgrade a test host over SSH to try the new RPMs.
- [Build checks](docs/builds.md#lint). Lint specs and RPMs and run each package's tests. To check
  [reproducibility](docs/builds.md#reproducible-builds), rebuild without compiler caches and compare the results with
  the original build.
- [Installer ISOs](docs/iso.md). Make a full ISO or a netinstall ISO. To try an installer patch, rebuild just the
  packages you're working on and use the latest builds of the others.
- [Virtual machines](docs/iso.md#booting-the-installer-locally). Run an unattended install in QEMU, boot the installed
  system and check for failed services. You can also drive the console, take screenshots and collect logs.

## Storage and releases

- [Shared storage](docs/remote-storage.md). Share source archives, builds and compiler caches with CI through S3.
  xcraft verifies signed manifests before using builds. `xcraft verify --fix` repairs damaged files from matching local
  copies or removes them so the next push can upload them again.
- [Upstream mirror](docs/upstream-mirror-design.md). Keep copies of pinned RPMs and base images so you can rebuild
  an older release after upstream repositories and registries drop the versions it needs.
- [Snapshots](docs/commands.md#distribution). See what would ship before building anything. Find out why a package
  appears on the ISO or compare the checkout with a published snapshot.
- [Publishing](docs/publishing.md). Publish signed repositories and ISOs in stages and keep older RPMs for rollback.
  `xcraft mirror` copies a stage's snapshots into a directory that mirrors sync from with rsync.
- [Release branches](docs/builds.md#maintenance-branches). Start a maintenance branch from a published snapshot.
  xcraft numbers fixes and previews so hosts can upgrade to the next mainline build.
- [Security fixes](docs/embargo-design.md). Build and test a fix under embargo using private storage. When the embargo
  lifts, copy the exact builds you tested to public storage without rebuilding them.

## Try a package change

Use Python 3.13 or later, [uv](https://docs.astral.sh/uv/) and Podman, which can run rootless. RPM and DNF run in the
container. `xcraft doctor` lists what else the host needs: Git LFS for imports, GPG for signing, SSH and rsync for test
hosts, and QEMU and UEFI firmware for the VM. Run these commands in `xcp-ng-dist`, which pins its own version of xcraft:

```bash
uv sync && source .venv/bin/activate
xcraft doctor                            # check host tools and configuration, or use --fix to set them up
xcraft status                            # see which packages still need a build
```

After editing the spec or patches in `base/xcp-python-libs/`:

```bash
xcraft bump xcp-python-libs -m "Fix error handling"
xcraft build --dry-run                   # preview the rebuilds and downloads
xcraft build xcp-python-libs --dependents
```

To try the changes, choose one of the following:

- Boot the installer in a local VM with `xcraft vm boot-iso`.
- Upgrade the package on a test host with `xcraft repo xcp-python-libs --host root@testhost --upgrade`.

Use `xcraft log host-installer` to inspect the build or `xcraft shell host-installer` to debug it. Commit the packaging
changes with `xcraft.builds` and, if it changed, `xcraft.lock`.

[Demo](DEMO.md) · [Command reference](docs/commands.md) · [How it works](docs/how-it-works.md) ·
[Developing xcraft](docs/development.md) · [Code map](docs/code-overview.md) · [Design notes](docs/)
