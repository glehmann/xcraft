"""An rpmlint check of xcraft's, installed in the lint image: it skips the analysis of the kernel modules.

BinariesCheck runs readelf, and more, on each ELF file of a package. A kernel package has about 2000 modules: their
analysis took 35 s of the 39 s rpmlint spent on it, and found nothing. The checks that need it are about the programs
and libraries of the user space, like their dependencies, rpaths, PIE and calls to libc, which the modules are not.

The analysis of a module is skipped as BinariesCheck skips that of a non-standard archive, like those of Go: after the
checks that need no analysis, like unstripped-binary-or-object. The other checks of rpmlint still look at the modules,
like their permissions.
"""

import re

from rpmlint.checks.AbstractCheck import AbstractCheck  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from rpmlint.checks.BinariesCheck import BinariesCheck  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from rpmlint.pkg import Pkg, PkgFile  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]

MODULE = re.compile(r"^/(usr/)?lib/modules/[^/]+/.+\.ko(\.(xz|gz|zst))?$")

_run_elf_checks = BinariesCheck.run_elf_checks


def _run_elf_checks_but_modules(self: BinariesCheck, pkg: Pkg, pkgfile: PkgFile) -> None:
    if MODULE.match(pkgfile.name):
        self.is_nonstandard_archive = True
        return
    _run_elf_checks(self, pkg, pkgfile)


BinariesCheck.run_elf_checks = _run_elf_checks_but_modules


class KernelModulesCheck(AbstractCheck):
    """No check of its own: its module patches BinariesCheck as rpmlint loads it, see Checks in lint._CONFIG."""
