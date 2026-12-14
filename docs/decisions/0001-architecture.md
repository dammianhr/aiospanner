---
description: "ADR-0001: why aiospanner wraps the experimental async Spanner client behind one backend module, and the emulator findings the design rests on."
---

# ADR-0001: Architecture of aiospanner

## Status

Accepted

## Date

2026-11-06

## Context

Python applications that use Cloud Spanner from an asyncio framework such as FastAPI have three options today, and none of them is complete:

- `sqlalchemy-spanner` (1.20.1) is the official SQLAlchemy dialect. It is synchronous and tightly coupled to the synchronous DB-API in `google.cloud.spanner_dbapi`: its reflection calls `connection.connection.database.snapshot()`, its execution context sets attributes on the synchronous connection, and `do_rollback` reads private transaction state. It requires `alembic` at install time, it has no vector types, and its reflected primary keys have no `name` key, which breaks `alembic revision --autogenerate` from Alembic 1.18 on (upstream issue googleapis/google-cloud-python#18841, open on 2026-11-06).
- `google-cloud-spanner` 3.64.0 added a native asyncio client (`google.cloud.spanner_v1.AsyncClient`), marked experimental. It has no SQLAlchemy integration.
- Hand-written clients over the low-level gRPC API reimplement sessions, transactions and result streaming, and tend to get them wrong (row assembly across `PartialResultSet` chunks, no retry on `ABORTED`, commits over the mutation limit).

aiospanner aims to be a complete, extensible async toolkit: a SQLAlchemy 2.1 asyncio dialect, a data API for mutations and partitioned DML, vector search, Alembic migrations and FastAPI integration. *Update, 2026-12-08: Alembic migrations and FastAPI integration are deferred; neither exists yet, and `examples/fastapi` shows the plain FastAPI pattern. Update, 2026-12-09: Alembic migrations are implemented; see ADR-0004. Update, 2026-12-09: FastAPI integration is implemented; see ADR-0005.*

## Decision

1. **Own SQLAlchemy dialect, `spanner+aiospanner`, built from `DefaultDialect`.** It does not depend on `sqlalchemy-spanner`, which is read as a reference only. The dialect is `is_async = True` and plugs into SQLAlchemy through `sqlalchemy.connectors.asyncio.AsyncAdapt_dbapi_*`.
2. **Own async DB-API on top of a `Backend` protocol.** No use of `google.cloud.spanner_dbapi`.
   - Statements compile to named `@param` binds.
   - Parameter types come from the compiled statement through `BindTyping.SETINPUTSIZES`: each SQLAlchemy type maps to a Spanner `param_types` value via `get_dbapi_type()`.
   - Text statements without type information fall back to type inference from the Python value.
3. **Two backends behind one protocol.**
   - `NativeBackend` (default) uses `AsyncClient`, and it is the only module that imports it.
   - `ThreadedBackend` runs the stable synchronous client in a bounded executor, as a fallback if the experimental API breaks.
4. **Read-write transactions use the public `Database.sessions_manager`** (`get_session(TransactionType.READ_WRITE)`, `Session.transaction()`, `put_session()`), so the client keeps managing multiplexed sessions.
5. **DDL is buffered by the DB-API and applied with one `update_ddl` call.**
   - Before applying DDL, a read-write transaction that only read is rolled back.
   - DDL in a transaction that already wrote raises `ProgrammingError`, because Spanner cannot apply both atomically.
6. **Aborted transactions surface as `TransactionAbortedError`** (a DB-API `OperationalError`). `run_transaction()` retries the whole unit of work. Statement replay with checksums is not implemented. *Update, 2026-12-09: the DB-API retries once the first read-write statement after DDL when that statement opened its transaction. Cloud Spanner can abort the first transaction after a schema change, and with nothing read in it yet there is nothing to compare, so the retry needs no checksum.*

## Spike findings

The design was validated against the Spanner emulator 1.5.59 with `google-cloud-spanner` 3.71.0, SQLAlchemy 2.1.8 and Alembic 1.20.1. The spike scripts were added in commit `76db270`, together with this ADR, and removed in `47fe96f`.

| Check | Result |
|---|---|
| `AsyncClient`: create database with `UUID`, `JSON`, `NUMERIC`, `ARRAY<FLOAT32>(vector_length=>N)` | Works |
| `update_ddl`: `STORING` and `NULL_FILTERED` indexes, `bit_reversed_positive` sequence, identity column, interleaved table with `ROW DELETION POLICY`, informational FK `NOT ENFORCED`, generated column, `ALTER COLUMN` with a full type | Works |
| `CREATE VECTOR INDEX ... STORING (...) OPTIONS (distance_type = 'COSINE')` | Works on the emulator |
| `run_in_transaction` with `INSERT ... THEN RETURN` through `execute_sql` | Works, returns typed rows (`uuid.UUID`) |
| Interactive transaction through `sessions_manager`: `execute_update`, read-your-writes, `batch_update`, `commit` | Works |
| `Database.batch()` mutations and `mutation_groups().batch_write()` | Works |
| `execute_partitioned_dml` | Works, returns the row count |
| KNN with `COSINE_DISTANCE`, `EUCLIDEAN_DISTANCE`, `DOT_PRODUCT` and an `ARRAY<FLOAT32>` parameter | Works |
| `APPROX_COSINE_DISTANCE` as sole `ORDER BY` key with `LIMIT`, with an alias, with `@{FORCE_INDEX=...}` and with a filter | Works on the emulator |
| `APPROX_*` wrapped in `1 - ...`, without `LIMIT`, or with a second sort key | Rejected by the emulator with `InvalidArgument`, so ANN query rules are testable locally |
| Array literal `[1.0, 0.0]` inserted into an `ARRAY<FLOAT32>` column | Rejected: the literal is `ARRAY<FLOAT64>`. Vector literals must be typed `ARRAY<FLOAT32>[...]`, and parameters typed `Array(FLOAT32)` |
| `OFFSET` without `LIMIT` | Syntax error: the compiler must render a `LIMIT` when only an offset is given |
| `IS DISTINCT FROM` | Works |
| Two concurrent read-write transactions on one row | The second `execute_update` raises `google.api_core.exceptions.Aborted` (a `Conflict`); its later `commit` raises `ValueError` |
| DDL sent through `execute_update` | `InvalidArgument`: DDL must go through `update_ddl` |
| `INFORMATION_SCHEMA` | Primary keys are named `PK_<table>`; `NOT NULL` columns appear as `CHECK` constraints named `CK_IS_NOT_NULL_<table>_<column>` that reflection must skip; `INDEXES.INDEX_TYPE` includes `VECTOR`; `COLUMNS.SPANNER_TYPE` reports `ARRAY<FLOAT32>(vector_length=>3)` |
| Minimal `is_async` dialect: `@name` binds, `SETINPUTSIZES` typing | The cursor received `INT64`, `UUID`, `STRING` and `BOOL` types for an ORM insert, including for `NULL` values |
| Core `INSERT ... RETURNING` compiled to `THEN RETURN` | Works |
| ORM `add_all`, `commit`, `select` | Works |
| Reflection over `INFORMATION_SCHEMA` from `AsyncConnection.run_sync` | Works through the dialect's own DB-API; the PK carries its name |
| `metadata.create_all` inside `engine.begin()` | The DDL applied, but the commit failed with "aborted due to concurrent schema change", because `has_table` had opened a read-write transaction. This led to decision 5 |

## Alternatives considered

### Subclass `sqlalchemy-spanner`

- Pros: reuses about 2,000 lines of compilers and reflection that are covered by the SQLAlchemy compliance suite.
- Cons: its reflection and execution hooks assume the synchronous DB-API, so an async dialect needs a shim that fakes `connection.database.snapshot()` from inside the greenlet; it forces `alembic` as a dependency; fixes such as #18841 wait for upstream releases.
- Rejected: the coupling would be permanent, and the parts we need to override are the ones that matter most.

### Thread-backed adapter over `google.cloud.spanner_dbapi`

- Pros: reuses a mature DB-API, including transaction replay with checksums.
- Cons: one thread per connection, as `aiosqlite` does; the DB-API's statement parsing and type inference stay in the path; no native async.
- Rejected as the default: it is kept conceptually as the `ThreadedBackend`, which uses the synchronous client directly, not the DB-API.

### Data API only, without SQLAlchemy

- Pros: smallest surface.
- Cons: no ORM, no Alembic, no reflection; every application rebuilds them.
- Rejected: SQLAlchemy and Alembic support are core requirements.

## Consequences

- The dialect's SQL coverage is our responsibility. The plan is to validate it with `sqlalchemy.testing.suite`, justifying every skipped test by a Spanner limitation in the dialect's `requirements.py`. That compliance suite is not in the repository yet: today the dialect is covered by its own unit and integration tests.
- The default backend uses an API that Google marks experimental. Only `aiospanner/backends/native.py` imports it, and the supported `google-cloud-spanner` range is `>=3.71,<4`.
- A unit of work that hits `ABORTED` is retried as a whole by `run_transaction()`. Code with side effects outside the database must not run inside it.
- DDL and DML cannot share a transaction. The DB-API enforces that instead of letting Spanner abort the commit.
- The emulator accepts vector indexes and enforces the ANN query rules, so ANN query shapes are tested locally. Recall and index behaviour still need a real Enterprise-edition instance.
