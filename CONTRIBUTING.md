# Contributing

Thank you for helping. To propose a change, open an issue for anything larger than a fix so that we can agree on the approach, fork the repository, make a branch, and open a pull request against `main` once the checks in [Commands](#commands) pass. Report a vulnerability as [SECURITY.md](SECURITY.md) describes, not in a public issue.

By submitting a contribution you license it under the Apache License 2.0 of this project, as section 5 of that license says. Everyone interacting with the project follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Set up

You need [uv](https://docs.astral.sh/uv/) and Docker. All commands run from the repository root.

```bash
uv sync --all-extras
```

That creates `.venv` with every extra and the development tools.

## Commands

| Task | Command |
|---|---|
| Lint | `uv run ruff check` |
| Check formatting | `uv run ruff format --check` |
| Type check | `uv run mypy` |
| Unit tests | `uv run pytest tests/unit` |
| Start the Spanner emulator | `docker compose -f docker/compose.yml up -d` |
| All tests | `SPANNER_EMULATOR_HOST=localhost:9010 uv run pytest` |
| Build the docs | `uv run mkdocs build --strict` |
| Preview the docs | `uv run mkdocs serve` |

CI runs the same checks, with the tests on Python 3.11 to 3.14 and a coverage floor of 90%:

```bash
SPANNER_EMULATOR_HOST=localhost:9010 uv run pytest --cov --cov-report=term --cov-fail-under=90
```

## Tests

- `tests/unit` needs no emulator. It covers compilation, value conversion, error mapping, and the backends and the DB-API through fakes.
- `tests/integration` needs the emulator and is skipped when `SPANNER_EMULATOR_HOST` is unset. The tests run against both backends through `db` and `engine` fixtures defined in each test module, and each test gets its own database.
- `tests/docs` imports every example in `docs_src/` and, with the emulator, runs each one on both backends. It also runs `examples/fastapi/app.py`.
- Tests marked `cloud` need a real Spanner instance and run only with `--run-cloud`. They create databases in the instance named by `AIOSPANNER_CLOUD_INSTANCE` (`projects/<project>/instances/<instance>`), which costs money, so use a project of your own and an instance meant for tests. Contributors do not need to run them: say in the pull request if your change calls for it.

Three things to know about the emulator:

- When two read-write transactions conflict, it aborts one of them at random: sometimes the one holding the lock, sometimes the one asking for it. A test of a conflict must accept either outcome.
- It reports an aborted batch DML statement as an RPC error. Spanner reports it in the response body. Code paths that depend on that difference need a unit test with a fake.
- It allows 100 databases per instance. A fixture that creates a database for every test drops it in its teardown with `await spanner_database_factory.drop(path)`, as `spanner_database_path` does; otherwise a full run fails with `429 Too many databases for instance` once it passes 100 tests.

Test files need unique names across `tests/unit` and `tests/integration`: pytest imports them by base name.

## Change checklist

- A behavior change comes with a test that fails without it, and an entry in `CHANGELOG.md` under `Unreleased`.
- A change that users can see updates the matching page in `docs/`. Put examples longer than a few lines in `docs_src/` as a complete script with `async def main()` that reads `DATABASE_URL`, and include it in the page with `--8<-- "<section>/<file>.py"`.
- Public functions and classes have Google-style docstrings and full type hints.
- A dependency change edits `pyproject.toml` and `uv.lock` together, with `uv lock`.
- Read the invariants in [ARCHITECTURE.md](ARCHITECTURE.md) before moving code between layers.

## Releases

This section is for maintainers. A release is a tag, not a merged pull request.

1. Open a pull request that sets `version` in `pyproject.toml` and moves the `Unreleased` entries of `CHANGELOG.md` under that version.
2. After it is merged, tag the merge commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
3. The `Publish` workflow checks that the tag matches `version`, builds the package and uploads it to TestPyPI with trusted publishing. TestPyPI rejects a version it already has, so every validation upload needs a new version, such as `0.1.0.dev1`.

Configure the trusted publisher once in TestPyPI: project `aiospanner`, owner and repository of this repository, workflow `publish.yml`, environment `testpypi`.

## Git

- Branches are named `<type>/<short-description>`, for example `fix/commit-retry`. Never push to `main`; open a pull request from your fork or from a branch.
- Commit messages are in English, in the imperative mood: a summary of at most 50 characters, then optional bullets.
- Commits, pull requests and docs carry no attribution footers and do not mention AI tools.
