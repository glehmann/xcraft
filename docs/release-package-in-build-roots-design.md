# Design: the release package of the distribution in the build roots

Status: implemented, but the hint, see [The hint](#the-hint).

## Context

A distribution has a release package, like XCP-ng's xcp-ng-release. It defines the macros of the distribution, like
`%dist`, and it replaces the release package of the upstream distribution, almalinux-release, which it obsoletes. Its
hosts have it, and no almalinux-release.

That makes a chicken-and-egg problem. The packages must build with the macros of the release package, but the release
package is itself a package of the distribution, built like the others.

xcraft solves it today without installing the release package in the build roots:

- `macro_files` in `xcraft.toml` names the file of the macros, `base/xcp-ng-release/macros.dist`. xcraft builds and
  parses every spec with it, the spec of the release package included. The release package installs the same file on
  the hosts, as `/etc/rpm/macros.dist`.
- The build roots keep almalinux-release, of the image. No build root may have xcp-ng-release: installing it would make
  dnf remove almalinux-release, a package of the image, which `[roots]` cannot record, see
  [lock-design.md](lock-design.md). The resolution of such a build root is an error.

The bitbake prototypes solve it differently:

- **xcpng-bitbake-proto** has two images. A bootstrap image, with almalinux-release, builds xcp-ng-release and
  branding-xcp-ng. A second image, with that xcp-ng-release installed, builds all the other packages. Its recipes
  give the graph by hand, and each spec is parsed when its recipe runs, in its image.
- **meta-xcpng**, its follow-up, has one image, of AlmaLinux's packages. `DIST_RELEASE_PACKAGES = "xcp-ng-release"`,
  in its `layer.conf`, makes all the recipes depend on xcp-ng-release, and `build-rpm.sh --install-first` installs it
  before `dnf builddep`, replacing almalinux-release. The recipes of xcp-ng-release and branding-xcp-ng set it empty,
  and build with almalinux-release. It parses the specs before building, for their `BuildRequires`, versions and
  sources, with `rpmspec --parse` and the macros of `RPM_MACROS`, given by hand in `layer.conf`, which "FIXME find a
  way to check for consistency with RPMs" notes.

## The problem

The build roots of xcraft are not the system of a host, nor what mock or koji would make from the published
repositories, see [rebuild-without-xcraft-design.md](rebuild-without-xcraft-design.md):

- **The macros of almalinux-release stay defined.** `macro_files` redefines those the two packages share, but
  almalinux-release also defines `%distcore`, `%__bootstrap`, `%dist_vendor`, `%dist_name`, `%dist_purl_namespace`,
  `%dist_home_url` and `%dist_bug_report_url`. A spec using one of them builds with xcraft, and differently in a root
  with xcp-ng-release.
- **The files of almalinux-release stay installed.** A package of ours shipping one of them conflicts with it in the
  build roots that install the package, even though it never meets almalinux-release on a host. xcp-ng-config names
  its preset of `disable *` `99-xcpng-default-disable.preset` only for that reason: xapi's build root installs it, as
  sm requires `xs-presets`, and almalinux-release ships `99-default-disable.preset`.
- **Nothing checks that the packages build the same in a root with xcp-ng-release.**

The bitbake prototypes have the opposite problem: xcp-ng-release and branding-xcp-ng build in another root than all
the other packages, with the macros of AlmaLinux, and nothing checks that they would build the same in a root with
xcp-ng-release. That is the case of the design below too, for the release package only.

## Goals

- Build every package in a root with the release package of the distribution, rather than the upstream one, but
  the release package itself and the packages it needs.
- Keep one image, and the lock's pins: no bootstrap image.
- Need no configuration beyond the specs.

Non-goals:

- Builds identical to those of mock or koji: this removes one difference, see
  [rebuild-without-xcraft-design.md](rebuild-without-xcraft-design.md) for the others.

## Considered

- **A bootstrap image, like xcpng-bitbake-proto.** The image would depend on a build of ours, so the scheduler
  would order images and builds, and the keys, the rpmdbs and the resolutions would be by image. It is the biggest
  change, and it keeps two kinds of build roots. meta-xcpng left it too.
- **A setting naming the packages of ours to install in all the build roots**, like
  `buildroot_packages = ["xcp-ng-release"]`, as meta-xcpng's `DIST_RELEASE_PACKAGES`. It works, but it repeats what
  the spec says already, xcp-ng-release obsoleting almalinux-release, and needs the exceptions of the packages built
  before it, which the graph knows: meta-xcpng sets it empty in the recipes of xcp-ng-release and branding-xcp-ng.

## Design: ours replace the packages of the image they obsolete

xcraft already replaces upstream packages by ours of the same name, in the root of the image and in the build roots,
like kernel-headers: `buildroots.buildroot()` resolves the replacements, `rpmbuild.root_replacements()` gives them to
`build.sh`, which runs `dnf distro-sync` on them with our repository first, and `graph.build_deps()` makes the packages
replacing those of the image build dependencies of all the others, but of the packages they need.

The design extends "of the same name" to "obsoleting it". A package of ours whose `Obsoletes` matches a package of the
root replaces it, like dnf replaces it on a host updated from our repositories. Today, that is xcp-ng-release only:
no other spec of xcp-ng-dist obsoletes a package of the image.

### Resolution

`buildroots.buildroot()` adds, to the packages of ours it installs, those obsoleting a package of the root, or of the
build root, like the swaps of the same name, which replace both: kernel-headers in the root, and with gcc in a build
root. It leaves out those it cannot have, the package itself and those it needs, like for the swaps of today. The
removed package is no longer an error when one of ours installed obsoletes it: the resolution gives it in `obsoleted`,
by package. A package of the root that dnf removes for another reason stays an error.

The loop of `buildroot()` tries the replacements of a build root all at once, and one at a time when that fails: one
ours cannot make, like an obsoleted package a tool of the build root needs, would keep all those tried with it
otherwise, like kernel-headers. `buildroots.replacing()` gives the
packages of ours replacing an upstream one, as dnf decides, with the versions of the obsoletes.

A package of ours obsoleting a package of a build root only, and not of the image, is a build dependency of the
packages of that build root only, like a swap of the same name there. None is today.

### The lock

The lock records nothing new. `[roots]` records, for a package, the upstream packages of its build root besides the
image's, with those ours replace in the build root, which it pins: those ours obsolete there go there too. Those of the
image, like almalinux-release, are in `[image]` already: the resolution finds that ours replace them from the specs,
like the swaps of the same name.

### The build

`build.sh` does not change: it keeps one command for both kinds of replacement, `dnf distro-sync` of the packages of
the root replaced, with our repository first, which `rpmbuild.root_replacements()` gives, with those obsoleted now.
`checks._check_build_root()` expects the build root without them. dnf follows the obsoletes there. In the image, with almalinux-release's repository and ours,
`dnf distro-sync almalinux-release` installs xcp-ng-release, "replacing almalinux-release", like
`dnf upgrade almalinux-release` and `dnf install xcp-ng-release`, tried on 2026-12-09. With our repository only, it
finds no almalinux-release to synchronize, and does nothing: the repository of the replaced package must be enabled,
as it is in `build.sh`.

In a build root, a package obsoleted by ours, not of the image, is not installed yet when `build.sh` replaces those of
the root: `dnf builddep`, with our repository first, must install ours. Whether it does is untested, as none is
today: `checks._check_build_root()` stops a build whose root differs from the resolution.

The packages of the image requiring the replaced one must accept the package replacing it. almalinux-repos, of the
image, requires `almalinux-release = 10.3-15.el10`, the exact version, and xcp-ng-release provides
`almalinux-release = 10.0-32.el10`: dnf then refuses to replace almalinux-release, whatever the command. xcp-ng-release
must obsolete almalinux-repos too, which its hosts do not have, rather than provide the exact version of
almalinux-release, which would change with each update of AlmaLinux. It then replaces two packages of the image.

### The order of the builds and the keys

`graph.build_deps()` makes the obsoleting package a build dependency of all the packages but those it needs, like the
replacements of the image today. Its build ID goes in all their keys. So:

- the release package builds first, in a root with almalinux-release, and with the macros of `macro_files`;
- all the other packages build after it, against it.

### The macros

`macro_files` stays, and xcraft still gives its macros to rpmbuild, in all the builds:

- **The parsing needs them.** xcraft parses all the specs before building anything, for the graph, the build roots,
  the names of the binary packages, the build IDs and the keys, and `xcraft status` and `build -n` parse without
  building. The release package is not built then.
- **The builds agree with the parsing.** A build against the release package gets the same macros twice, from the
  installed `/etc/rpm/macros.dist` and from `macro_files`, which are the same file: a change of `macros.dist` builds
  the release package again, and all the packages against it. The release package and the packages it needs get
  them from `macro_files` only.

meta-xcpng needs the macros before building too, to parse the specs: it gives them by hand, in `RPM_MACROS`, which
must agree with xcp-ng-release, and nothing checks it. `macro_files` reads them from the file xcp-ng-release installs,
so they cannot differ. xcpng-bitbake-proto parsed no spec before building, its recipes giving the graph by hand. xcraft
could parse in two stages, parsing and building the release package first, then parsing the others in a root with
it, but planning would then need a build, and still know which spec to parse first: what `macro_files` gives.

### The hint

An `Obsoletes` added to a package of ours, of a package of the image, now makes it a build dependency of all the
others, and builds everything again. `xcraft status` shows them all outdated, triggered by it:
`outdated (triggered by xcp-ng-release)`, as it names the new dependencies too. A hint naming the replacement, before
building, could tell why:

```
xcp-ng-release replaces almalinux-release in the build roots: all the packages are built against it
```

## Consequences

- **A change of xcp-ng-release builds everything again.** Today, only a change of `macros.dist` does. Auto-reuse keeps
  the builds whose packages do not change, but they still build. So xcp-ng-release should keep only what the
  installation of a host needs from it, and move the rest to other packages, like the presets moved to xcp-ng-config.
- **The first build builds everything again,** with new build roots. That checks that no package depends on
  almalinux-release, its macros or its files: those whose packages change get new builds, the others keep theirs.
- **The build roots look like a host.** A package of ours may ship a file of almalinux-release, like
  `99-default-disable.preset`, but in the build roots of the release package and of the packages it needs.
- **The build roots get Python.** xcp-ng-release ships `xcp/branding.py`, for which rpm requires `python(abi)`: all
  the build roots get python3, and what it needs, like tzdata, which the root of the image does not have. rpm then
  compiles the Python files of the packages, and a missing `BuildRequires: python3` goes unseen again, as before the
  minimal build root, see [minimal-build-root-design.md](minimal-build-root-design.md). The bitbake prototypes have
  it too, and so would mock or koji, which install xcp-ng-release. Moving `branding.py` to a subpackage, which
  python3-xcp-libs and xapi-core, its users, would require, keeps Python out of the build roots.

## Decisions

- **`build.sh` replaces with `dnf distro-sync`,** for the packages of the same name and those obsoleted, see
  [The build](#the-build).
- **Ours replace what they obsolete in the build roots too,** not only in the image, like the swaps of the same name,
  see [Resolution](#resolution).
- **`xcraft repo --upgrade` shares no code with the resolution.** It finds the packages of ours obsoleting those of a
  host in a shell script on the host, with rpm, and the resolution in the container, with the API of dnf, on the root
  of the image: they share the rule, a package of the same name or obsoleted, which [builds.md](builds.md) gives once.
  It is a few lines on each side.

## Prerequisite

- xcp-ng-release obsoletes almalinux-repos, see [The build](#the-build).
