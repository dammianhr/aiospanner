---
description: "ADR-0004: how aiospanner runs Alembic migrations through one implementation for both GoogleSQL and PostgreSQL-dialect Cloud Spanner databases."
---

# ADR-0004: Alembic migrations through one implementation for both dialects

## Status

Accepted

## Date

2026-12-09

## Context

Alembic finds its DDL implementation by `dialect.name`, through `alembic.ddl.impl.DefaultImpl` subclasses that declare a `__dialect__`. Alembic has no entry point for implementations: the subclass has to be imported before `MigrationContext.configure` runs. The dialect name is `spanner` for GoogleSQL and for PostgreSQL-dialect databases (ADR-0003), so one implementation serves both.

The behavior of the dialect under Alembic was checked on emulator 1.5.60 with Alembic 1.20.1 and SQLAlchemy 2.1.10, through an implementation that only set `__dialect__ = "spanner"` and `transactional_ddl = False`:

| Operation | GoogleSQL | PostgreSQL |
|---|---|---|
| `create_table`, `add_column`, `drop_table`, `rename_table`, `create_index`, `drop_index`, unique, foreign key and check constraints, `bulk_insert` | Works | Works |
| `alter_column(nullable=)` | Emits `SET NOT NULL`, which Spanner rejects: GoogleSQL restates the type, `ALTER COLUMN c STRING(50) NOT NULL` | Works |
| `alter_column(type_=)` | Emits `ALTER COLUMN c TYPE ...`, a syntax error: GoogleSQL has no `TYPE` clause | Works for widening; Spanner rejects `INT64` to `STRING` with a clear message |
| `alter_column(server_default=)` | Emits `SET DEFAULT 'x'`, a syntax error: GoogleSQL needs `SET DEFAULT (expression)` | Works |
| `alter_column(new_column_name=)` | Syntax error | Rejected: only `RENAME TO` on a table is supported |
| `UPDATE alembic_version SET version_num = ...` | Rejected: Spanner cannot update a primary key column | Same |
| DML and then DDL in one migration | `ProgrammingError`: Spanner cannot apply DDL and DML in one transaction | Same |
| Autogenerate on a schema with every column type, a vector column, unique, check and foreign key constraints and indexes (Alembic does not compare check constraints) | No differences | Three false differences: a `server_default` reported as changed, and a unique constraint reflected as a unique index |

## Decision

1. **Registration.** Best effort: an Alembic that cannot be imported gives a warning, never an error for an engine. `aiospanner.alembic` defines `SpannerImpl(DefaultImpl)` with `__dialect__ = "spanner"`. `SpannerDialect.get_dialect_cls` imports the package when Alembic is installed, so resolving the URL registers it: `alembic upgrade` needs no import in `env.py`, and offline mode (`--sql`), which creates no engine, finds it too. Importing `aiospanner.alembic` stays valid for the Python API. Core modules never import Alembic. One implementation serves both dialects; the differences are branches on the dialect class.
2. **Version table.** `version_table_impl` builds `alembic_version(row_id STRING(36) PRIMARY KEY DEFAULT GENERATE_UUID(), version_num STRING(32) NOT NULL)` with a unique constraint on `version_num` (`spanner.generate_uuid()` on PostgreSQL). Alembic keeps updating `version_num` in place, which is not a key column, and branches and merges work because every head is one row. `version_table_pk=False` is ignored: every Spanner table needs a primary key.
3. **Transactions.** `transactional_ddl = False`. Alembic then runs one logical transaction per migration. The DB-API buffers the DDL and applies it with one schema update when the transaction commits or before the next statement that is not DDL, which in Alembic is the write of the version row. A migration that runs DDL after DML raises the existing `ProgrammingError`; the documented way is `with op.get_context().autocommit_block():`. The implementation never commits on its own, so a migration cannot commit behind its author's back. DDL is not atomic with the version row: a crash between them leaves the schema ahead of the version, which `alembic stamp` repairs; the guide recommends `if_exists` and `if_not_exists` for such migrations.
4. **Operations.** The implementation compiles what Spanner supports and raises `CommandError` with the reason, before sending any DDL, for what it cannot do:
    - GoogleSQL `alter_column` renders the type and the nullability as one statement in Spanner's syntax, and `SET DEFAULT (expression)` or `DROP DEFAULT`. A change of nullability needs `existing_type` and a change of type needs `existing_nullable`, because the statement restates what it does not change and would drop `NOT NULL` otherwise. PostgreSQL uses the standard forms, and restates `NOT NULL` after a type change because Spanner drops it.
    - Renaming a column, adding or dropping a primary key and setting comments raise `CommandError` with the alternative (add, backfill, drop). `batch_alter_table` recreates tables, which Spanner cannot do for tables with data, and is not supported.
    - A change of type makes Spanner drop the column's default, and a change of type or, on GoogleSQL, of nullability redefines the column: the implementation sets the default again from `existing_server_default`.
    - `rename_table`, indexes (`NULL_FILTERED`, `STORING`, vector), unique, foreign key and check constraints, and `INTERLEAVE IN PARENT` and `ROW DELETION POLICY` in `create_table` pass through the existing DDL compiler.
    - `drop_table` drops the indexes the table still has first, read from the database, because Spanner refuses to drop a table with indexes and a unique constraint is one. Offline mode drops none: the migration drops them.
5. **Autogenerate.**
    - On PostgreSQL a reflected unique index that backs a declared unique constraint counts as that constraint, and defaults compare without the cast Spanner prints (`'0'::bigint` is `0`).
    - `compare_indexes` also compares `spanner_storing` and `spanner_interleave_in`, and `spanner_null_filtered` on GoogleSQL, which a PostgreSQL database does not report. A change produces a drop and a create.
    - Vector indexes are not reported by `Inspector.get_indexes`. A comparator reads `get_vector_indexes` and proposes the vector indexes the metadata declares and the database lacks. Their options are not reflected, so a change of options is not detected, and a vector index that the metadata no longer declares is not reported. The comparator queries only the tables whose metadata declares a vector index.
    - Table options (`spanner_interleave_in`, row deletion policy) are rendered in generated `create_table` calls but not compared: Spanner cannot change an interleave parent in place.
    - Types of this package render by their short name with `from aiospanner.sqlalchemy import Vector` in the generated file.
6. **Vector indexes in migrations.** `op.create_index` names columns without their types. The vector index compiler accepts an untyped first column and lets Spanner validate it; a column whose type is known still has to be a `Vector`.
7. **Async.** `env.py` is Alembic's async template: `async_engine_from_config` and `connection.run_sync(do_run_migrations)`. Alembic is synchronous and the template starts its own event loop with `asyncio.run`, so call the `alembic.command` functions from a thread (`asyncio.to_thread`) when an event loop already runs. It works on both backends (`?backend=threaded`) and both dialects (`?dialect=postgresql`). `examples/alembic` ships it.
8. **Dependency.** The `alembic` extra is `alembic>=1.18,<2`. The tests passed on 1.18.0 and 1.20.1; CI runs the locked 1.20.1.
9. **Offline mode** (`alembic upgrade --sql`) renders the same DDL and is covered by tests.

## Alternatives considered

- **Delete and insert the version row instead of updating it.** `HeadMaintainer` is not meant to be overridden, so it would mean replacing `MigrationContext` internals. A surrogate key needs no patch.
- **Keep `version_num` as the primary key and fail on the first upgrade.** Leaves every user to patch the version table.
- **Commit implicitly before DDL that follows DML.** Hides the loss of atomicity. `autocommit_block` is explicit and is Alembic's own mechanism.
- **Reflect the schema in `batch_alter_table` and recreate tables.** Spanner cannot copy a table with data to a new one in a schema change, and the copy would not be atomic.
- **Reuse the implementation of `sqlalchemy-spanner`.** It targets the synchronous DB-API; it was read as a reference and nothing was copied.

## Consequences

- One more optional dependency and one more subpackage; the core still imports without Alembic.
- A migration is not atomic: its DDL applies in one batch and the version row follows. After a failure the schema can be ahead of `alembic_version`.
- The first transaction after a schema change can be aborted by Cloud Spanner, at a statement or at the commit; the DB-API retries it once. A commit is replayed only for a transaction that ran DML without `THEN RETURN`, and only commits if each statement affects the same number of rows as before, because the row count is the one result the caller saw that the replay could change. `tests/cloud/test_cloud_replay.py` provokes that abort on Cloud Spanner with wound-wait (an older transaction writes a column the younger one read, and Spanner aborts the younger one at its commit): the replay commits when the counts match and raises the original abort when one differs. The emulator cannot abort a commit on demand.
- Changing an index option, such as `spanner_storing`, is a drop and a create. Spanner builds the new index in the background, and queries that force the index can fail meanwhile.
- A column rename needs three steps (add, backfill, drop) in the migration.
