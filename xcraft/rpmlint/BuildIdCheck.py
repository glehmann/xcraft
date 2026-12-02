"""An rpmlint check of xcraft's, installed in the lint image: the literal build IDs of a spec, +b<n>.

A development build, like 1+b2~1.dev, compares lower than its final build, 1+b2, and matches other patterns. A build
made against the development builds of its dependencies, the same as the main branch's, is reused for their final
builds, with which the comparisons of its build could go otherwise; and a development build does not satisfy the
dependencies its final build does. Only what the Provides declare, not what they compute, the comments and the
changelog name builds harmlessly.
"""

import re
from pathlib import Path

from rpmlint.checks.AbstractCheck import AbstractCheck  # ty: ignore[unresolved-import]  # pyright: ignore[reportMissingImports]
from rpmlint.pkg import Pkg  # ty: ignore[unresolved-import]  # pyright: ignore[reportMissingImports]

BUILD_ID = re.compile(r"""[^\s'"=<>!|&()\[\],;]*\+b\d+(?![A-Za-z0-9])[^\s'"=<>!|&()\[\],;]*""")
SECTION = re.compile(
    r"^%(package|description|prep|generate_buildrequires|conf|build|install|check|clean|files|changelog|pre|post|preun"
    r"|postun|pretrans|posttrans|preuntrans|postuntrans|verifyscript|(file|transfile)?trigger\w*)\b",
    re.IGNORECASE,
)
COMMENT = re.compile(r"^\s*#")
PROVIDES = re.compile(r"^\s*Provides\s*(\([^)]*\))?\s*:", re.IGNORECASE)
COMPUTED = re.compile(r"%(\{(lua|expr):|\(|\[)")
"""The expressions of a line, from which on what a Provides declares is computed rather than literal."""


class BuildIdCheck(AbstractCheck):
    """Report the literal build IDs of a spec, but in what its Provides declare, its comments and its changelog."""

    def check_spec(self, pkg: Pkg) -> None:
        """Report the literal build IDs of the spec `pkg`, line by line."""
        changelog = False
        for number, line in enumerate(Path(pkg.name).read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if section := SECTION.match(line):
                changelog = section[1].lower() == "changelog"
            if changelog or COMMENT.match(line):
                continue
            scanned = line
            if PROVIDES.match(line):
                scanned = line[computed.start() :] if (computed := COMPUTED.search(line)) else ""
            for found in dict.fromkeys(BUILD_ID.findall(scanned)):
                pkg.current_linenum = number
                self.output.add_info("W", pkg, "literal-build-id", found)
        pkg.current_linenum = None
