# Quality Checks

- After modifying Python code, run `uv run ruff format <files>`.
- Run `uv run ruff check --fix <files>` before completing the task.

# Code Style

- Prefer compact code. Do not assign an expression to a variable when it reads clearly as-is.
- Avoid abstractions unless they actually reduce complexity. Apply DRY only to identical use cases, or to duplicated
  code large enough to warrant it. YAGNI.
- Keep comments few, only where they help understand the code, and keep them in sync with the code.
- Keep names short when their type, docstring or module makes them clear. Rename only names that mislead, like the
  same word used for different kinds of values.
- Keep the line length at 120 and the code formatted by ruff.

# Naming and Layout

- Name functions after what they return or do: a noun for what they return (`templates_hash`, `verified_image`), a
  verb for an action (`copy_iso`, `assemble_iso`). Avoid vague words like `work`, `find`, `make` or `build` when the
  name could say what exactly is found, made or built.
- Tell related functions apart by what they start from or produce (`checkout_iso` and `snapshot_iso`), not by
  synonyms like `build` and `make`, or by a leading underscore alone.
- Use singular and plural for one item and all of them (`snapshot_iso` and `snapshot_isos`).
- Don't use a verb like `verify` or `check` for a function that returns a value; `check_*` raises and returns nothing.
- Add a suffix like `_dir` or `_hash` only when the name would be vague without it. Don't add one to names that are
  already clear, like `root` or `state`.
- Import the module rather than the function when the function's name is generic (`container.run`,
  `resolution.prepare`) or would collide with a local name (`publish.snapshot` and a `snapshot` parameter).
- Make helpers private when only their module uses them, and extract one only when that reduces complexity, not to
  pair it with a similar function.
- Order definitions in groups, with helpers before their callers: data models; fingerprints and keys; names and
  paths; cache helpers; remote operations; assembly; entry points.
- Start docstrings with what the function returns or does; put the exceptions and edge cases after.

# Type Analysis

- Run `uv run ty check <files>` before completing the task.
- Type all function signatures with builtin generics.
- Do not use quoted type annotations; `from __future__ import annotations` handles forward references.
- Do not use `Any`; model the required interface with a concrete type or protocol.

# Runtime Validation

- Use `pydantic.BaseModel` for config, state, and data crossing the CLI/file boundary.

# Tests

- Write the tests in Dave Farley's style, as executable specifications of xcraft's behavior: check what it does, not
  how, through its public functions and the CLI rather than private functions, call counts or internal caches, so a
  refactoring that keeps the behavior breaks no test.
- Keep the tests deterministic: no network, no wall clock nor sleep racing the code, no `if` skipping a check, and
  assertions whose failure shows what differs.
- Avoid mocks when possible: test on the test project, its packages and the upstream ones of `tests/upstream/`, in the
  real build environment. Add toy upstream packages there for the versions or architectures a test needs.
- Mock only what cannot happen for real in a test, like a race between two commands, or a file edited during a build.
- Name the tests `should_<behavior>[_when_<condition>]`, after what xcraft does in the words of its domain, not after
  the functions they call: `should_fetch_pushed_builds_rather_than_building_them`.
- Check one behavior by test. Keep the steps of a scenario in one test when they need the state of the previous ones,
  or when separate tests would repeat expensive builds, publications or boots only to separate their checks.
- Mind the time of the suite: no new test building, publishing or booting for a rare case, which a check of a function
  can cover; what the containers make is shared by the tests, see `tests/shared.py`, but for those of the
  `real_containers` fixture.
- Keep the number of tests minimal: extend the test of the same scenario rather than adding one whose checks overlap
  it. Check a validation on its values directly, with one case through the CLI, and parametrize only the cases going
  through different code, not the rows of a table.
- Put a test in the file of its area, which its docstring states, like `test_project.py` or `test_repo.py`. Share the
  helpers of several files in `tests/__init__.py` and their fixtures in `conftest.py`, like `root`, rather than
  importing them from another test file.

# Emulation

- Use emulation only when it is impossible otherwise, like for the builds of another architecture. Run the rest
  natively: dnf for another architecture with `--forcearch`, or the `arch` substitutions of its API (see
  `container.run_natively()` and `container.run_dnf()`), and the tools whose output does not depend on the
  architecture, like createrepo_c, rpmsign or rpm2cpio, in the image of the host (`project.on_host()`).
