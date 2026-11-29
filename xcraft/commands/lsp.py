"""xcraft lsp."""

from __future__ import annotations

import typer

from xcraft.builds import lint as linter
from xcraft.project import Project


def lsp() -> None:
    """Run the language server of the specs for editors, on stdin and stdout: diagnostics as you type, macros,
    completion and fixes. See docs/builds.md.

    It is rpmls, with the diagnostics of xcraft lint --spec, filtered in lint/<package>.rpmlintrc, the definitions of
    the macros and their documentation, completion, and the fixes of the findings.
    """
    # not using the project while the editor runs, which would hold xcraft clean off: rpmls copies the macro files
    # again, when removed
    raise typer.Exit(linter.serve(Project.find(use=False)))
