# Design: rebuilding the packages without xcraft

Status: a goal, partly met. The macros of the distribution are in a file of the project, see `macro_files`; the rest
below is to do, and no rebuild has been tried with mock yet.

## The goal

A distribution built by xcraft must be rebuildable from its published source packages without xcraft: by mock, koji
or rpmbuild, in a build root of the upstream packages, of its own packages and of their `BuildRequires`. xcraft is
how the distribution is made, not a condition to build it: a user, a downstream or an auditor must be able to
rebuild a package from its SRPM, and get the same package, ideally the same bytes.

Non-goals:

- xcraft's own guarantees in those rebuilds: the pinned upstream packages, the build keys, the build numbers given
  once, the signatures.

## What a rebuild has

- The source packages, in each snapshot, `base/Source/`: the spec, the patches and all the sources, the archives
  xcraft keeps in the remote storage included.
- The build dependencies: our packages and the upstream ones of the snapshot, in `base/<arch>/`, and those of the
  build roots only, in `build/<arch>/`, see [Publishing](publishing.md).
- The macros of the distribution, `%dist`, `%xcpng`, `%source_release`..., in the file a package of the distribution
  installs, like xcp-ng-release's `/etc/rpm/macros.dist`, which xcraft builds with too, see `macro_files` in
  [How it works](how-it-works.md): a build root installing that package has them.

## What is missing

- **The build number.** xcraft gives it to rpmbuild, `-D 'autorev +b<n>'`, which `%dist` uses: the spec in the SRPM
  keeps `%{?autorev}`, so a rebuild without the define makes `1.xcpng8.99` rather than `1+b42.xcpng8.99`, a lower
  release, another package. The number is in the `Release` of the SRPM, and in `xcraft.builds`, but a rebuilder must
  know to pass it again. The prototypes with bitbake have the same problem, from the PR service, or none, without
  build numbers.
- **The same bytes.** The macros of the build policy stay in `[macros]` of `xcraft.toml`: `_binary_payload`,
  `clamp_mtime_to_source_epoch`, `_find_debuginfo_dwz_opts`, and those it undefines, `_unique_build_ids`,
  `_unique_debug_names`, `_unique_debug_srcs` and `_package_note_flags`, which a macro file cannot undefine. The build
  root's `archives.lua` makes the static archives deterministic. A rebuild without them makes the same files, but
  other bytes.
- **A documented rebuild.** The mock configuration: AlmaLinux, the repositories of a snapshot, the distribution's
  package of macros in the build root, and the defines above.

## Possibilities

- **The build number in the SRPM.** xcraft could write `%global autorev +b<n>` at the top of the spec it puts in the
  SRPM, not in the spec of the project: `rpmbuild --rebuild` would then make the published release without any
  option, in mock or koji too. See [The build number in the SRPM](#the-build-number-in-the-srpm).
- **The build policy in a package.** A file of the macros of the build policy, `macro_files` after the distribution's,
  installed by a package for the build roots only, like RHEL's `redhat-rpm-config`, not by the hosts, where it would
  change the packages users build; with the undefines documented for the rebuilders.

## The build number in the SRPM

Looked into on 2026-12-09, not implemented.

**The change.** `build.sh` would write `%global autorev <suffix>` in the spec of the build tree, before `Release:`,
when the build has a suffix, before rpmbuild, and keep its time, `STAGED_TIME`, with `touch -r`, for the same SRPMs: in
place of a placeholder, see [The placeholder](#the-placeholder). The spec of
the project does not change, nor its parsing. `build.sh` is in the recipe of the builds: the change builds all the
packages again.

**Reuse.** The comparisons of the identical rebuilds look at the binary packages only, so the rebuilds of the change
reuse the builds of before, with their SRPMs, without the line. That is right: a reused build keeps the SRPM its
binary packages were built from, signed with them. The line comes with the next real change of each package, or with
`xcraft build --no-reuse`, which gives all the packages new build numbers. Until then, a rebuild of an SRPM without the
line needs `--define 'autorev +b<n>'`, the suffix of its release.

**Linked packages and the shell.** `prepare_tree()` writes the spec of the build tree again before each build, the
spec of a package linked to its source tree too, see `links.stage()`: the line is added once, to that spec. `xcraft
shell` runs `build.sh` without a suffix: no line, as there is no `-D autorev` there today.

**The lines of the spec.** A line added before `Release:` would shift by one the lines of the spec that rpmbuild names
in the logs, like `warning: line 21: ...`: right for the spec of the build tree, one off from the spec of the project.
`xcraft lint` runs rpmlint on the spec of the project, whose lines do not move. The ways looked into to avoid the
shift, but the placeholder:

- **`rpmbuild -bb` on the spec of the project, and `-bs` on the spec with the line.** It does not work: the SRPM of
  `-ba` has the dynamic `BuildRequires`, which `%generate_buildrequires` gives, and the one of `-bs` does not. With
  rpm-build 4.19.1.1 of EL10, for a spec generating `coreutils` and `sed >= 1`: the SRPM of `-ba` requires `bash`,
  `coreutils` and `sed >= 1`, the one of `-bs` requires `bash` only. The published SRPMs of packages like
  xcp-python-libs would lose them, and `build.sh` reads them from the SRPM after the build.
- **The line in place of a blank line before `Release:`,** and added only without one: the lines of 37 of the 51
  specs of xcp-ng-dist would not move, but which ones do would depend on the layout of each spec.
- **The lines shifted back in what xcraft shows,** `line N:` of rpmbuild made `line N-1:`: it depends on the
  messages of rpm, and the raw logs stay shifted.

### The placeholder

Each spec has a line for it, before `Release:`, which `build.sh` replaces, so that the lines do not move: the comment
`# xcraft: autorev`, without `%`, which rpmbuild warns about in comments. It changes nothing for the builds without
xcraft, like those of the bitbake prototypes, nor for the parsing of xcraft, with its `-D autorev`.

- **`build.sh`** replaces it in the spec of the build tree, and fails without it, rather than adding a line.
- **`xcraft lint`** checks that the spec of the project has it once, before `Release:`, and names the line to add, and
  where, when not.
- **`xcraft import`** adds it to the specs it imports.

It costs a line in each spec, once, 51 in xcp-ng-dist, and a difference from the `import/*` branches, which a merge from
xcp-ng-rpms may conflict with at the top of the spec, like any change there: none once the repositories of xcp-ng-rpms
have it too.

## The x86_64_v2 platform

Found on 2026-12-09, in a build of xcp-ng-dist with xcp-ng-release in the build roots, see
[release-package-in-build-roots-design.md](release-package-in-build-roots-design.md).

- **The architecture of the packages.** mock builds for x86_64_v2 with `--target x86_64_v2`, like the bitbake
  prototypes: its packages are `.x86_64_v2`, like AlmaLinux's, and `%ifarch x86_64_v2` is true. xcraft runs rpmbuild
  without `--target`: its packages of the x86_64_v2 platform are `.x86_64`, and `%ifarch x86_64_v2` is false.
- **The flags of the compilers.** redhat-rpm-config compiles for x86-64-v3 on EL10 but when `%x86_64_v2` is defined,
  which `/etc/rpm/macros.x86_64_v2` does, of almalinux-release for x86_64_v2. xcp-ng-release installed it under
  `%ifarch x86_64_v2`: built by xcraft, it did not, and a root with it rather than almalinux-release, like a rebuild
  with mock, compiled for x86-64-v3, which x86-64-v2 hosts cannot run. xcp-ng-release 8.99.0-15 installs it under
  `%if 0%{?x86_64_v2}`, which almalinux-release defines in its own build root. On aarch64, almalinux-release has
  `macros.dist` only, which xcp-ng-release replaces.
- **Python.** xcp-ng-release requires `python(abi)`, for its `xcp/branding.py`: a root with it has python3, unlike
  the build roots of xcraft with almalinux-release.
- **The macros of almalinux-release** that `macros.dist` does not define, `%distcore`, `%__bootstrap` and the
  `%dist_*`, are not in a root with xcp-ng-release. No spec of xcp-ng-dist uses them.
