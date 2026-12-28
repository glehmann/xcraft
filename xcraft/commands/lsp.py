"""xcraft lsp."""

from __future__ import annotations

import typer

from xcraft.builds import editors
from xcraft.project import Project


def lsp() -> None:
    """Start the RPM spec language server for editors.

    xcraft runs specls over stdin and stdout. It shows diagnostics from xcraft lint --spec as you type, with filters
    from lint/<package>.rpmlintrc. It provides macro definitions and documentation, fixes and completion, including
    dependencies on upstream packages.

    Editor actions can bump a release, update to the version typed in the spec or resolve Release and %changelog
    conflicts. See docs/builds.md.
    """
    # not using the project while the editor runs, which would hold xcraft clean off: specls copies the macro files
    # again, when removed
    raise typer.Exit(editors.serve(Project.find(use=False)))
