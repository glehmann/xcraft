# Commands

The commands are grouped as in `xcraft --help`, after the packages of their code, see
[Code structure](code-overview.md#code-structure).

## Packaging

| Command | Description |
|---|---|
| `xcraft import <pkg or srpm>... [--branch b] [--url u] [--repo r]` | Import the history of packages from their packaging repositories, or source RPMs, as the git branches `import/<pkg>/<branch>` to merge, new packages into `base/`, or `<r>/` |
| `xcraft import --all` | Import again the packages which have import branches of histories, not of source RPMs, on their branches |
| `xcraft bump <pkg>... [-m message]` | Bump the release of packages, with a changelog entry, empty to fill in without `-m`, `3.5.1` rather than `3.6` while it is upstream's `3.5` of the latest import, under master's by a sub-number on a preview, `1.1.12.1`; with a warning for a package the branch bumped already: its latest changelog entry is not the one of the branch it forks from |
| `xcraft bump <pkg> --version v [-m message]` | Update a package to a new version, with the archive of its `Source0`, and the packages of the same version; the changelog entry is `Update to <v>` by default |
| `xcraft patchset [repo] [--package p] [--base ref] [--first n] [--adopt] [--no-changelog] [--no-bump] [-m message]` | Update the patches of a package with the commits of the current git branch, from the developer's repository, listing those changed in the latest changelog entry, unless `--no-changelog`; in a new one, of a bumped release, with the summary `-m`, when the latest one is released, unless `--no-bump` |
| `xcraft resolve [<pkg>...]` | Resolve the conflicts of the release and changelog of the specs left by a merge, a rebase or a cherry-pick: the branch's bump after its official line's, see [Merging the specs](builds.md#merging-the-specs); without packages, those of `xcraft.lock` too, see [Merge conflicts](lock-design.md#merge-conflicts) |
| `xcraft merge-spec BASE OURS THEIRS [-o output] [--path PATH]` | The same for a merge in progress: the merge driver of git, which xcraft configures for the files of `merge=xcraft` in `.gitattributes`, or a merge tool of jj |
| `xcraft link [tree...] [--package p]` | Link packages to their source trees, the git trees of their projects, to build them as they are, for the development builds, or show those linked (see [Linking a package to its source tree](builds.md#linking-a-package-to-its-source-tree)) |
| `xcraft unlink [pkg...]` | Unlink packages from their source trees, all by default |
| `xcraft history <pkg>` | Show the commits changing a package, with `git log`: its directory, and its lines in `xcraft.builds` |

## Build environment

| Command | Description |
|---|---|
| `xcraft lock` | Show the lock of upstream packages, the same for all the architectures, and the lock of the builds |
| `xcraft lock --outdated [<pkg>...]` | Show what `--update` would change, without changing it, and fail then, for CI |
| `xcraft lock --arch <arch> --set <name> [--requires p...] [--provides c...] [--buildrequires c...]` | Record the dependencies a build of `<name>` found on `<arch>`, which `--locked` shows with these commands; `--no-requires`, `--no-provides` and `--no-buildrequires` for none (see [Dependencies](dependencies.md)) |
| `xcraft lock --update [<pkg>...]` | Update locked packages, all or some (binary or source names), to the latest version all the architectures have, with its source package published, looked for natively, on any machine |
| `xcraft graph <pkg> [--dependents] [--upstream] [--flat]` | Show the packages a package is built against as a tree, or the packages built against it; `--upstream` adds the upstream binary packages; `--flat` only lists them, ours in build order |
| `xcraft reuse <pkg>... [--built-against <pkg>]` | Reuse the builds of the main branch despite changes, but to the packages' own directories, or despite updates of the `--built-against` packages only, upstream ones or ours they are built against (see [Reusing builds](builds.md#reusing-builds)) |
| `xcraft reuse --from <rev> [<pkg>...]` | Restore builds from a first-parent commit of the main branch only when their original build keys match the current inputs. Package names limit the selection (see [Restoring builds](builds.md#restoring-builds)) |
| `xcraft reuse --check` | Check the build IDs as `--locked` does, and that the main remote storage has the builds they restore, signed, on all their architectures: for CI, before merging |

## Builds

| Command | Description |
|---|---|
| `xcraft status [<pkg>...] [--local]`, or `st` | Show the version of each package not ready, of all with `--full`, or of the given ones, with its build number and development build suffix, and whether its build is ready, built or fetched, or being built or queued by a running build, here or on the builder of the architecture, or built remotely but not yet in the local cache, or fetchable from the remote storage, unless `--local`; read-only: the lock updates it needs stay in memory, for the next command to save |
| `xcraft build [<pkg>...]` | Build packages, all by default, and the packages they need, skipping what is already built |
| `xcraft build <pkg> --no-deps` | Build only the given packages |
| `xcraft build <pkg> --dune-cache` | Build with the cache of dune, for the development builds of a developer iterating on a package: faster, but never the same as the builds of the main branch, nor reusing them |
| `xcraft build [<pkg>...] --jobs 2` (`-j`) | Build two packages at once, those independent of each other, see [Builds at once](builds.md#builds-at-once) |
| `xcraft build [<pkg>...] --no-reuse` | Give new build IDs to the rebuilds identical to the builds of the main branch, for an architecture lacking those builds |
| `xcraft build [<pkg>...] --local` | Build here, rather than on the builder of the architecture, see [Remote builders](builds.md#remote-builders) |
| `xcraft build <pkg> --dependents` | Also build the packages built against them |
| `xcraft build <pkg> --dry-run` (`-n`) | Show what would be built, and how long it took last time |
| `xcraft build [<pkg>...] --fetch=needed\|none` | Only fetch from the remote storage the builds the packages to build need, like CI, which then only builds what the storage misses; or fetch nothing, and build what is not cached locally |
| `xcraft build <pkg> -v` | Show the build log while building |
| `xcraft build <pkg> --locked` | Fail the builds that would change the lock of upstream packages, and at the end, the command when the builds found dependencies that the lock of the builds does not have, with the commands recording them, for CI |
| `xcraft build --ids [--locked]` | Only update the build IDs in `xcraft.builds`, without building, or check them |
| `xcraft build --ids --check-against REV` | Only check the build IDs going to the official branch at `REV`: as `--locked` after a push from it, even for an exceptional rewrite, which doesn't descend from it (see [Build IDs](builds.md#build-ids)) |
| `xcraft build [<pkg>...] --dev NAME` / `--final` | Development builds with another name than `dev`, or `$XCRAFT_DEV`; or final builds, without development suffixes (see [Development builds](builds.md#development-builds)) |
| `xcraft build [<pkg>...] --lint` | Fail the development builds on the errors of rpmlint, as the final builds do, rather than only showing them (see [Lint](builds.md#lint)) |
| `xcraft build [<pkg>...] --no-lint` | Do not lint the development builds, to build faster while iterating; the final builds always are (see [Lint](builds.md#lint)) |
| `xcraft build [<pkg>...] --nocheck` | Without running the tests of the specs, their `%check`, for faster iterations; also for `repo`, `iso` and `vm boot-iso`, not with `--final` (see [Builds without their tests](builds.md#builds-without-their-tests)) |
| `xcraft log <pkg> [--step build] [--grep regex] [--last/-n n]` | Show the log of the build of a package ready for its inputs, built here or fetched, or else of its last build here, like a failed one, in `$PAGER` on a terminal |
| `xcraft log <pkg> -f` | Follow the log of a running build, until it ends |
| `xcraft info <pkg>` | Show the build of a package ready for its inputs, built here or fetched: its version, build key and architecture, when it was built and how long it took, the key which signed it, its directory, and its source, binary and debug packages with their sizes |
| `xcraft info <pkg> --all` | Compare all the builds of the package in the cache, one by line, the latest first |
| `xcraft shell <pkg>` | Open a shell in the build tree of a package, given by name or by a path in its directory, like `xcraft shell .` in it, with its build dependencies installed and its sources prepared, where `rpmbuild -ba SPECS/<spec>` builds it in the root of the builds, with the network, unlike the builds, `dnf install` installs other packages in that root, `dnf --enablerepo='*' install` upstream packages not pinned yet, to try them, and `root` opens a shell in the root, the commands shown before the prompt |
| `xcraft lint [<pkg>...] [--dev NAME \| --final]` | Lint the specs of packages, all by default, and the binary packages of their builds, when built, with rpmlint and Fedora's rules; fails on errors (see [Lint](builds.md#lint)) |
| `xcraft lint --spec <file>...` | Lint one spec as it is on disk, without its builds, printing only what rpmlint finds, or several with several `--spec`: for the scripts and the hooks of git (see [In the editors](builds.md#in-the-editors)) |
| `xcraft reproduce [<pkg>...] [--with-caches] [--times N] [--dev NAME \| --final] [--local]` | Build the packages again, all by default, alone, without their compiler caches nor anything fetched, and check that they are the same as their builds, which must be ready, built or in the remote storage; keeping the rebuilds which differ in `.xcraft/reproduce/` (see [Reproducible builds](builds.md#reproducible-builds)) |
| `xcraft repo <pkg>... [--dependents]` | When they have development builds, a repository of them alone, for test hosts, with a hint at the packages built against them to build before committing, unless `--dependents` |
| `xcraft repo <pkg>... --host h [--upgrade] [--install BINARY]` | The same, copied to test hosts over ssh, `ssh://[user@]host[:port]` for another port, and upgraded there, or installed, with `--install` for each binary package the hosts don't have |
| `xcraft repo <pkg>... --vm [--upgrade] [--install BINARY]` | The same, for the VM `xcraft vm boot-iso` installed, running |
| `xcraft repo [<pkg>...] [--output dir]` | Build packages, all by default, and what they need, put them in a repository, and check that everything they require is available |
| `xcraft iso [<pkg>...] [--netinstall] [--output f] [--volume-id/-V id] [--locked] [--dev NAME \| --final] [--nocheck] [--local]` | Make the installation ISO, from a local snapshot (see [Installation ISO](iso.md)), on the builder of the architecture, if any, unless `--local`; with packages, a partial one, `...-partial.iso`, of those built only and of the latest builds of the others, to iterate quickly, with a hint at the packages built against them to build before committing |
| `xcraft lsp` | Run the language server of the specs, specls, for the editors, with the code actions of `xcraft bump` and `xcraft resolve` (see [In the editors](builds.md#in-the-editors)) |
| `xcraft clean [<pkg>...] [-n] [--keep-days DAYS] [--reset] [--local]` | Free disk space: remove what xcraft did not use in the last 15 days, or DAYS, 0 for whatever its age. The build trees, compiler caches, and the old entries of those still used, caches of dune and outdated builds, signed or not, of the given packages or all; with all, what they share: temporary files, local repositories, outdated ISOs and metadata, checks and downloads, logs of removed packages, source archives no package has that the remote storage has, and the images and pinned repositories of the machine but the checkout's. The current builds, ISOs and metadata stay, but with `--reset`, which ignores age too. The host architecture by default, see `--arch`; the builders are cleaned too, each for its own, with the same options, unless `--local`. When the disk of a builder is full, the RPMs dnf downloaded there go first, then its least recently used build trees and compiler caches, whatever their age, until there is enough room to clean it; `-n` shows what would be removed and how much space it would free |
| `xcraft timings [--days N] [--command C] [--top N]` | Show what the commands of the project spent their time on, from `.xcraft/logs/timings.jsonl`, which each command appends to: by command, then by step, as the commands show them, and by phase of the resolutions, with their numbers of runs and their median, 90th percentile, longest and total durations |

## Distribution

| Command | Description |
|---|---|
| `xcraft contents [--set s] [--json] [--why <pkg>] [--diff <ref>] [--diff-stage <remote>@<stage>[/<snapshot>]] [--markdown]` | Show the packages the snapshot of the checkout would have, without building: by set, `base`, `build` and their sources, `iso` and `install.img`; why a package is in each set; or what changed since a revision of git or jj, or a published snapshot, see contents-design.md |
| `xcraft publish [repos\|isos] [--stage s] [--locked] [--local] [--dev-key] [--dev NAME] [--arch a] [--summary FILE] [--fetch-only] [--withdraw] [--diverge-from COMMIT]` | Publish a snapshot of the distribution, its repositories and its ISOs, or only those given, for all the architectures or `--arch`, as the stage's latest one; a `--local` one is of the host's architecture by default; `--dev` in dev mode, like the CI of a pull request; `--summary` writes where it is published, as Markdown; `--fetch-only` fails rather than build a package or make an ISO the remote storage misses, and with `--locked`, promotes a commit with its build IDs as recorded; `--withdraw` publishes even when the snapshot withdraws packages of the latest one, on a stage with `withdrawals = false`, but the stable one, which only a promotion publishes; `--diverge-from` publishes a checkout that doesn't descend from the commit of the latest snapshot, once reviewed, see [Publishing](publishing.md#promotions-and-the-published-history) |
| `xcraft branch maint [<name>] [--release <release>] [--stage s] [--from storage] [--at <commit>]` | Make the maintenance branch `maint/<name>` of a release, the release by default, at the commit of the latest snapshot of its stable stage, that of `[publish.stable]` by default, with a first commit declaring `maintenance = "<name>"` in `xcraft.toml`, see [Maintenance branches](builds.md#maintenance-branches) |
| `xcraft branch embargo <name> [--release <release>] [--stage s] [--from storage] [--at <commit>]` | Make the embargo branch `embargo/<name>` of a release, at the commit of the latest snapshot of its stable stage, with a first commit declaring `embargo = "<name>"`, see [embargo-design.md](embargo-design.md) |
| `xcraft branch preview <name> [--at <commit>]` | Make the branch of a preview, `preview/<name>`, from master, with a first commit setting `preview` in `xcraft.toml`, see [Previews](builds.md#previews) |
| `xcraft mirror DIR --stage s [--check] [--from main\|dev]` | Copy the latest snapshots of a stage to DIR, for the mirrors to sync from by rsync, or check the copy against its manifests |
| `xcraft unpublish --stage s [--snapshot DATE]... [--to main\|dev]` | Remove a stage of the remote storage, all its snapshots, like that of a closed pull request, or only its dated snapshots given by `--snapshot`, even damaged |
| `xcraft prune [--keep-days DAYS] [-n] [--to main\|dev]` | Remove the builds of the remote storage no publication has, and the ISOs pushed no snapshot of the ISOs has, pushed more than DAYS days ago, 15 by default, and cancel the uploads unfinished for more than a day, like a weekly job of CI |

## Machines

| Command | Description |
|---|---|
| `xcraft vm boot-iso [<pkg>...] [--iso f\|URL \| --stage s [--from storage]] [--netinstall] [--disk f] [--headless] [--start] [--dev NAME \| --final] [--nocheck] [--local]`, or `vm boot` | Build the ISO, on the builder of the architecture unless `--local`, and boot its installer in a local QEMU VM, creating a virtual disk if missing, then with `--start` its installed disk; with `--netinstall`, the netinstall ISO, made here, serving its repository to the VM over HTTP while it runs; `--iso` takes a URL too, and `--stage` boots the ISO published in a stage |
| `xcraft vm start [--foreground]` | Start the VM again from its installed disk, without the ISO, with the options of `xcraft vm boot-iso`, and return once it runs |
| `xcraft vm <command>` | Inspect a VM, read its console, send input, save diagnostics, or stop it |
| `xcraft vm status [--json]`, or `vm st` | Show whether the VM runs, what it boots, its machine and how to log in |
| `xcraft vm wait [--reboot]` | Wait for the boot of the VM to finish, and show its state and failed units |
| `xcraft vm stop [--force]` | Shut the guest down with the ACPI power button, stopping QEMU after `--timeout`, or at once with `--force` |
| `xcraft vm destroy [--yes]` | Stop the VM and delete its session, with its disk, for a new installation |
| `xcraft vm ssh [<command>...]` / `xcraft vm ssh-copy-id` | Log in as root in the VM, or run a command in it; install your SSH key there |

## Storage

| Command | Description |
|---|---|
| `xcraft login [<remote>]` / `xcraft logout [<remote>]` | Store, once checked, or remove the S3 credentials of a remote storage, `dev` by default, in the desktop keyring, under their name, `credentials` in `xcraft.toml`, or else the S3 endpoint: those of all the remotes of the same name, whose buckets `login` shows readable or not |
| `xcraft push --from private --to main` | Copy from the private storage, server-side, the source archives and the final builds of the checkout main does not have, for a release under embargo |
| `xcraft push` | Upload everything the remote storage misses: the source archives and the builds of all packages, with the `index.html` pages of their directories, and the resolutions |
| `xcraft push sources [<pkg>...] [--check] [--unfetchable] [--to main\|dev\|private\|auto]` | Upload cached sources, or check the selected bucket; defaults to dev, auto picks private on an embargo branch |
| `xcraft push builds [<pkg>...]` | Upload the current builds missing from the remote storage, for CI |
| `xcraft push isos [--to main\|dev]` | Upload cached full and netinstall ISOs matching the checkout |
| `xcraft push upstream [<rpm>...] [--to main\|dev]` | Copy the pinned upstream packages the upstream copy misses, or add the given RPMs, by URL or path, like a version a repository dropped |
| `xcraft push image [--to main\|dev]` | Copy the base image of the architecture from its registry to the remote storage, as the registry serves it, which the builds pull it from once the registry drops it |
| `xcraft push resolutions` | Upload the resolutions of the project as it is, which new checkouts fetch rather than resolving, for CI |
| `xcraft push index` | Make the `index.html` pages of all the directories of the remote storage |
| `xcraft push ccache [<pkg>...]` | Update the compiler caches of the remote storage with those of the packages, for CI |
| `xcraft fetch [--final]` | Download everything the caches miss: the current builds of all packages, but of those with development builds, unless `--final`, then their source archives |
| `xcraft fetch sources [<pkg>...]` | Download the source archives missing from the source cache, from the remote storage, or else from the source of the spec with their URL |
| `xcraft fetch builds [<pkg>...] [--final]` | Download the current builds missing from the build cache |
| `xcraft fetch ccache [<pkg>...]` | Add to the local compiler caches of the packages the entries of the remote storage |
| `xcraft verify [<path>...] [--remote <name>] [--published] [--fix [--delete-unreadable]]` | Check that the files xcraft stored are intact: the local caches, or a remote storage with `--remote`, whose source archives, builds, ISOs and other files are downloaded and compared with their recorded checksums; the published repositories and ISOs too with `--published`; only under the given paths, if any. `--fix` uploads again what the local caches have an identical copy of, or else deletes it, for the next push to upload it again: not during a push or a publication, see [Publishing](publishing.md) |

## Setup

| Command | Description |
|---|---|
| `xcraft doctor [--fix]` | Check host prerequisites, including QEMU, UEFI firmware and KVM, even outside a project. Inside a project, also check architecture emulation and remote storage. With `--fix`, show and confirm commands to install missing tools and configure rootless podman and emulation, using the host distribution's package manager. Also check the builders, see `$XCRAFT_BUILDERS`, and with `--fix`, provision them from an SSH account with sudo: uv, then `xcraft doctor --fix --builder` there, which checks only what a builder needs |
| `xcraft key create` / `xcraft key show [--export]` | The developer's key, which signs the builds of dev mode, made by the first one otherwise |

## Global options

| Command | Description |
|---|---|
| `xcraft <command> --trace` | Show stack traces on errors |
