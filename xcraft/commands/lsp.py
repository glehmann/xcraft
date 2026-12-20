"""xcraft lsp."""

from __future__ import annotations

import typer

from xcraft.builds import editors
from xcraft.project import Project


def lsp() -> None:
    """Run the language server of the specs for editors, on stdin and stdout: diagnostics as you type, macros,
    completion, fixes, and xcraft bump and xcraft resolve. See docs/builds.md.

    It is specls, with the diagnostics of xcraft lint --spec, filtered in lint/<package>.rpmlintrc, the definitions of
    the macros and their documentation, completion, of the dependencies with the upstream packages too, and the fixes of
    the findings; and the code actions bumping the
    release, updating to the version typed in the spec, and resolving the conflicts of the release and changelog.
    """
    # not using the project while the editor runs, which would hold xcraft clean off: specls copies the macro files
    # again, when removed
    raise typer.Exit(editors.serve(Project.find(use=False)))
