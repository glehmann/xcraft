"""Write as JSON the installed packages.

They are read from the database of rpm, without the metadata of the upstream repositories, which may not have them
anymore: those built by xcraft have the repository ``xcraft``, those of the repository of our builds, whose id in the
containers is ``xcraft-<project id>``, the others ``upstream``, without their SHA-256, which only their downloads
checked, see xcraft.buildenv.pinned. Run as root in the build environment, with the dnf python API: ``record.py <output>
[<root> <arch>]``, those of its root, /buildroot, of the RPM architecture of the platform, or of the image, /, by
default.
"""

import json
import sys
from pathlib import Path

import dnf


def main() -> None:
    """Record the installed packages."""
    base = dnf.Base()
    base.conf.read()
    base.read_all_repos()  # of the image, not those of the root
    if len(sys.argv) > 2:  # noqa: PLR2004, the root
        base.conf.installroot = sys.argv[2]
        # those of ours of its architecture, which the host may only emulate
        base.conf.substitutions["arch"] = sys.argv[3]
        base.conf.substitutions["basearch"] = dnf.rpm.basearch(sys.argv[3])
    for repo in base.repos.iter_enabled():
        if not repo.id.startswith("xcraft-") or repo.id == "xcraft-pinned":
            repo.disable()
    base.fill_sack(load_system_repo=True)
    ours = base.sack.query().available()
    Path(sys.argv[1]).write_text(
        json.dumps(
            {
                "installed": {
                    p.name: {
                        "evr": p.evr,
                        "arch": p.arch,
                        "source": p.source_name,
                        # built here, rather than from the same version upstream
                        "repo": "xcraft" if ours.filter(name=p.name, evr=p.evr, arch=p.arch) else "upstream",
                        "sha256": "",
                    }
                    for p in base.sack.query().installed().filter(name__neq="gpg-pubkey")
                },
            }
        )
    )


if __name__ == "__main__":
    main()
