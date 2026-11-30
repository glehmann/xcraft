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
  option, in mock or koji too. That line must stay out of the build key and out of the comparisons of the identical
  rebuilds, which would otherwise see every SRPM change with its number.
- **The build policy in a package.** A file of the macros of the build policy, `macro_files` after the distribution's,
  installed by a package for the build roots only, like RHEL's `redhat-rpm-config`, not by the hosts, where it would
  change the packages users build; with the undefines documented for the rebuilders.
