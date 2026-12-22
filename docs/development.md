# Development

See [Concepts and code map](code-overview.md) for the core concepts, build flow, and where to implement features.

```bash
make install    # the dependencies, with the dev ones, and the pre-commit hooks
make check      # ruff, ruff format, ty, typos and zizmor, like the GitHub workflows, without changing anything
make fix        # ruff's fixes, like the order of the imports, the formatting, and the typos
make test       # pytest, in parallel; the build tests need podman, and the network the first time, for the image
```

Each check also runs alone, by the id of its hook in `.pre-commit-config.yaml`, like `make ty`. The workflows run for
the pushes to master and the pull requests, those of forks too. The tests run in parallel with pytest-xdist, each worker
with its own Garage server for the tests of the remote storage: `pytest -n0` runs them in one process, like to debug one
with `--pdb`. `pytest -m 'not podman'` runs the tests which need no container, in seconds: the others have the `podman`
marker. The tests have upstream packages of their own too, built once from the specs of `tests/upstream/` into a
repository on this machine, `tests/upstream/repos/`, with versions to update to, some for one architecture only. What
the tests resolve, and what their builds and the other containers of `tests/shared.py` make, are shared by the tests
and kept in `tests/resolutions/` for the next runs, until unused for a week: by all they are given, like the command,
the image, the scripts and the files of the volumes, but the signatures of the RPMs. So the tests run them once, and
again when they change, like after a change of `xcraft/buildenv/scripts/`. A test of what differs each time, like
`xcraft reproduce`, or of when the builds run, has the `real_containers` fixture, which runs them for real.

The images, volumes and containers of the tests are in `tests/podman/`, apart from yours, about 16 GB which the first
run downloads and builds. The tests remove the images built more than 14 days ago when they start. `podman unshare rm
-rf tests/podman` removes everything, when no test runs. To see them: `CONTAINERS_STORAGE_CONF=tests/podman/storage.conf
podman ps -a`.
