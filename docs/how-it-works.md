# How it works

**Project.** Like git, xcraft works on the project of the current directory: the first of it and its parents with an
`xcraft.toml`. If none is found, it searches the parents of the xcraft executable, so an installation in a project's
virtualenv can find that project from elsewhere. `XCRAFT_PROJECT` can point to another one, like in the tests.
XCP-ng's is xcp-ng-dist, which pins the version of xcraft it uses: run `uv sync` there, then `uv run xcraft`, or
`xcraft` in its activated `.venv`.

**Packages.** The packages are grouped by the repository they are published in: `<repo>/<pkg>/`, like `base/xen/`,
for the `repositories` of `xcraft.toml`, `["base"]` by default. Their names are unique across the repositories. Each
package directory holds a spec and its sources, except the source archives: they are listed with their SHA-256 in
`<repo>/<pkg>/sources`, and stored in `.xcraft/cache/sources/<sha256>/<filename>`. Packages come into the project
with their history, see [Import](import.md). The spec of a package is `<pkg>.spec`, or its only spec; other specs are
sources of the main one.

**Metadata.** All specs are parsed by rpm in the build environment, so that macros and conditionals are evaluated as
in a build. The result is cached until a package directory or the image changes.

**Dependencies**: see [Dependencies](dependencies.md).

**Build environment.** xcraft builds a container image from a base image pinned by digest, AlmaLinux 10 for XCP-ng,
with only the configured repositories, AlmaLinux 10 and its EPEL for XCP-ng, the configured RPM macros (`%dist`...)
and the packages builds expect, with those xcraft uses, in their locked versions, and in `/buildroot`, its root, the
packages builds expect only, the `packages` of `xcraft.toml`, where the builds run: not the tools of xcraft, like dnf or
Python, which the build roots only have when the specs require them. The image is tagged with a hash of its
definition, so it is only built again when the configuration or the locked versions of its packages change.

**Builds.** Each build runs in a fresh container, in its root: the dnf of the image installs there the `BuildRequires`
of the spec, as the root reads it, then the dynamic ones if any, then `rpmbuild` runs in the root, a chroot, see
`buildenv/scripts/chroot.py`, with stdin from `/dev/null`, and without the network, like koji and mock: in a container
with only the loopback interface, as the build dependencies come from the repository of the pins, and without gaining
privileges, so that `sudo` cannot change the build root once recorded. It runs against a local repository of what was built here, with a priority
over the other repositories, so a package built locally always wins: one of its own, of the builds of its dependencies,
as the packages independent of each other build at once, see [Builds at once](builds.md#builds-at-once). A build result is cached in
`.xcraft/cache/builds/<fingerprint>/<arch>/<pkg>/<key>`, by its signer, under its [build key](builds.md#build-keys), with
the manifest of its packages, `manifest.asc`, signed by the same key: written when it is built or signed again by
another key, or the one of its tree when it is fetched. The builds use a cached build only as its manifest lists
it, its packages and their SHA-256, or else remove it, to fetch or build it again, but in a dry run, which takes it as
missing; a publication or a push checks them too, and refuses it. `xcraft verify` tells those which
are not, like the builds cached by older xcraft versions, without, which `xcraft verify --fix` removes. A build whose log gets larger than 256 MiB,
like a test suite looping forever, is stopped. A failed build shows the end of its log. When the trace of a scriptlet
runs a macro as a command, like `+ %py3_shebang_fix script`, a hint tells that the build root doesn't define it: a
`BuildRequires` is missing, or is under a `%if` that is false. After the install, the static archives of the build root are
made as `ar`'s deterministic mode makes them, without the times and owners of their files, which `strip` writes
again: the same objects make the same archives.

**Locking.** The commands changing the project (`build`, `repo`, `shell`, `import`, `bump`, `clean`) cannot run at the
same time; the others, like `log -f` or `status`, can run during a build. `clean`, which removes what the commands
read, like `.xcraft/tmp/` and the caches, runs alone: it fails when another command runs, and the commands started
during it wait for it, but `log`.

**Releases.** `xcraft bump` increments the last number of the `Release` outside of macros, which is the XCP-ng part
of releases like `1%{?xsrel}.3%{?dist}`, and adds a changelog entry for the resulting version, as rpm evaluates it.
A `Release` still equal to the one of the latest import of upstream merged, see [import.md](import.md), gets `.1` at
its end instead, before its macros: `3.5` becomes `3.5.1`, rather than `3.6`, which upstream would take next. The
import is the latest commit with an `Imported-from` trailer changing the spec, in the history of the checkout, or of
the parents of the working copy of jj.
With `--version`, it sets the `Version`, or the macro it is made of, like `%{usver}`. It sets the `Release` to 1, with
the macros it ends with, like `%{?dist}`, when the epoch and version of all the binaries advance, on all the platforms.
When some binaries keep theirs, like device-mapper in lvm2, it bumps the `Release` instead, and it refuses a version
that lowers one. It then downloads the archive of the new `Source0`, which must be its URL, and
replaces the old one in `sources`. The packages of the same archive, listed together in `same_version` in
`xcraft.toml`, like `kernel` and `kernel-headers`, get the same version.

**Configuration** is in `xcraft.toml`, which also marks the root of the project. Its settings are optional, but
`base_image`, `platforms` and `repos`:

```toml
base_image = "ghcr.io/almalinux/10-base:10.2@sha256:..."   # image the build environment is made from
platforms = ["linux/amd64/v2", "linux/arm64"]   # the platforms of the builds, one at a time
packages = ["rpm-build", "redhat-rpm-config", ...]   # the root of the builds: what specs may assume
same_version = [["kernel", "kernel-headers"]]   # updated together by xcraft bump --version
release_in_files = ["kernel"]          # their files have their release: compared with the main branch's build number
main_branch = "master"                 # the branch the build IDs are numbered against, master by default
macro_files = ["base/xcp-ng-release/macros.dist"]   # files of RPM macros of the build environment, before [macros]
[ccache_size]                          # the maximum size of the compiler cache of packages, 5G by default
kernel = "20G"
[macros]                               # RPM macros of the build environment
dist = "%{?autorev}.xcpng8.99"
_unique_build_ids = false              # false undefines a macro of rpm, for rpmbuild and the parsing of the specs
[repos.baseos]                         # the only repositories of the build environment, {arch} being its RPM arch
baseurl = "https://repo.almalinux.org/almalinux/10/BaseOS/{arch}/os/"   # or file:///..., mounted in the containers
gpgkey = "file:///etc/pki/rpm-gpg/RPM-GPG-KEY-AlmaLinux-10"   # a file of the base image, or a URL, with:
fingerprints = ["..."]                 # the keys its URLs must give, which are not files of the image
gpgcheck = false                       # optional, without gpgkey: its packages are not signed, nor checked
includepkgs = ["foo"]                  # optional: the only packages taken from this repository
arches = ["x86_64_v2"]                 # optional: the only architectures it is for, like AlmaLinux's EPEL
[extra_upstream]                       # RPMs not available in these repositories, by URL, of their SHA-256
foo = { url = "https://.../foo-1.0-1.noarch.rpm", sha256 = "..." }
```

The settings of XCP-ng are in the `xcraft.toml` of xcp-ng-dist, and those of the tests in `tests/project/xcraft.toml`,
the project they copy.

**Architectures.** xcraft works on one platform at a time: the one of the RPM architecture given with `--arch`, like
`aarch64`, or in `$XCRAFT_ARCH`, or else the host's, `x86_64_v2` on an x86_64 host. So `xcraft build foo` builds `foo`
for one architecture only. Another architecture is built under emulation, with podman and qemu-user-static: its root
only, on the tools of the host, natively, which install its packages with `dnf --forcearch`, the qemu registration
needing the `F` flag to run the binaries of the root, a chroot: `xcraft doctor` checks it, and
`xcraft doctor --fix` installs the emulator and registers it in `/etc/binfmt.d/`, with systemd-binfmt, or else directly. The emulation is fine for the small packages, but slow for
the large ones, which are for native builders, which share their builds through the [remote storage](remote-storage.md). xcraft solves the metadata of the repositories of an emulated
architecture natively, in its dnf cache: under emulation, that takes most of the time of dnf. Each architecture has its
lock, its build environment image, and its builds, in `.xcraft/cache/builds/<fingerprint>/<arch>/`. AlmaLinux rebuilds EPEL for
`x86_64_v2` only: the other architectures get Fedora's.
