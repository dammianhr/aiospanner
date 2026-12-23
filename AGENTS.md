# AGENTS.md

aiospanner is an async toolkit for Cloud Spanner: a SQLAlchemy 2.1 asyncio dialect (`spanner+aiospanner`) for GoogleSQL and PostgreSQL-dialect databases, an async DB-API, a data API for mutations and partitioned DML, vector search (a `Vector` column type, distance functions and vector index DDL) and pytest helpers for the emulator. It depends only on `google-cloud-spanner` and `sqlalchemy[asyncio]`; everything else is an optional extra. Alembic migrations (`aiospanner.alembic`) come with the `alembic` extra. The `fastapi` extra adds `aiospanner.fastapi`, a lifespan, session dependencies and error handlers for FastAPI apps.

## Reading order

1. `README.md`: what the library does and how to install it.
2. `ARCHITECTURE.md`: layers, codemap and invariants. Invariants live there only.
3. `docs/decisions/`: why things are the way they are. `0001-architecture.md` records the design and the emulator findings it rests on; the other records cover retry priority, the PostgreSQL dialect, Alembic, the FastAPI integration and Spanner Graph.
4. `CONTRIBUTING.md`: development setup and the full command list.

## Commands

All commands run from the repository root with [uv](https://docs.astral.sh/uv/).

```bash
uv sync --all-extras                       # create .venv with every extra and the dev group
uv run ruff check && uv run ruff format --check
uv run mypy                                # strict, src/aiospanner only
uv run pytest tests/unit                   # no emulator needed
docker compose -f docker/compose.yml up -d # Spanner emulator on localhost:9010
SPANNER_EMULATOR_HOST=localhost:9010 uv run pytest
uv run zensical build --strict
```

`scripts/check.sh` runs the lint, format, mypy, unit test and docs build commands above (it is what the Stop hook runs). It leaves out the emulator and `cloud` tests.

Integration tests (`tests/integration`, and the runs in `tests/docs`) are skipped when `SPANNER_EMULATOR_HOST` is unset. Tests marked `cloud` run only with `--run-cloud` and need a real instance: never run them without explicit confirmation from a maintainer.

## Rules

- Only `src/aiospanner/backends/native.py` may import `google.cloud.spanner_v1.AsyncClient` or anything under `google.cloud.spanner_v1._async`. The async API is experimental upstream; keeping it in one module is what lets `ThreadedBackend` replace it.
- Do not import `google.cloud.spanner_dbapi` or `sqlalchemy-spanner` (`google.cloud.sqlalchemy_spanner`). The dialect and the DB-API are our own; `sqlalchemy-spanner` may be read as a reference; code copied from it needs its Apache-2.0 notice in a `NOTICE` file (none exists today because nothing was copied).
- Core modules must import without optional extras. numpy support imports numpy lazily, the test plugin is the only module that imports pytest, `aiospanner.alembic` is the only package that imports Alembic (`SpannerDialect.get_dialect_cls` imports it only when `find_spec("alembic")` finds Alembic), and `aiospanner.fastapi` is the only one that imports FastAPI; nothing in the core imports it.
- Bind every value as a query parameter. Identifiers cannot be bound: quote them with the dialect's identifier preparer.
- Public functions and classes have Google-style docstrings (`Args:`, `Returns:`, `Raises:`) and full type hints. `mypy --strict` must pass.
- A behavior change ships with tests and a `CHANGELOG.md` entry under `Unreleased`. A user-visible change updates the matching page in `docs/`.
- Code examples in the docs longer than a few lines live in `docs_src/` as complete scripts (`async def main()` reading `DATABASE_URL`) and are included with `--8<--`. `tests/docs` imports each one and runs it against the emulator on both backends.
- Dependency ranges live in `pyproject.toml`; `uv.lock` pins the dev environment. Change both together with `uv lock`.
- Python floor is 3.11 (SQLAlchemy 2.1 requires it): no `type X = ...`, PEP 695 generics, `typing.override` or `itertools.batched`.

## Git

- Commit messages are in English, imperative mood, a summary of at most 50 characters plus optional bullets.
- Branches are `<type>/<short-description>` (`feature/`, `fix/`, `docs/`). Open pull requests against `develop`; never push to `develop` or `main`.
- No attribution footers or mentions of AI tools in commits, pull requests or docs.
