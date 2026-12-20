"""Write the upstream packages dnf may choose from for an architecture, as specls reads them with --packages, to
complete and describe the dependencies of the specs in the editors: those of the locked versions of their source
packages, and the latest of the others, which the lock gets once a spec requires them.

Run as root, natively, with the dnf python API, like resolve.py: ``packages.py <input> <output>``, with an input of
resolve.py, of which it reads what Candidates does. The output has, for each package, a line of its name, version and
summary, each followed by a tab, then its provides, one per line, as dnf repoquery writes them with a --queryformat of
%{name}, %{evr}, %{summary} and %{provides}, separated by tabs.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from candidates import Candidates  # next to it, in /xcraft


def main() -> None:
    """Write the packages of the input to the output, by name."""
    candidates = Candidates(json.loads(Path(sys.argv[1]).read_text()))
    with Path(sys.argv[2]).open("w") as out:
        for name, p in sorted(candidates.binaries.items()):
            summary = " ".join(p.summary.split())  # on one line, without tabs
            out.write(f"{name}\t{p.evr}\t{summary}\t" + "\n".join(map(str, p.provides)) + "\n")


if __name__ == "__main__":
    main()
