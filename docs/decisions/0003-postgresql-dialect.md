---
description: "ADR-0003: why PostgreSQL-dialect Cloud Spanner databases are a configuration of aiospanner and not a second library."
---

# ADR-0003: PostgreSQL-dialect databases are a configuration, not a second library

## Status

Accepted

## Date

2026-12-08

## Context

Cloud Spanner creates a database with one of two dialects, GoogleSQL or PostgreSQL, and the choice is permanent. aiospanner spoke GoogleSQL only: its compiler emits `@name` parameters, backtick identifiers, `THEN RETURN` and types such as `INT64` and `STRING(MAX)`, and its reflection queries use `TABLE_SCHEMA = ''` and `IN UNNEST`. A PostgreSQL-dialect database uses `$1` parameters, double-quoted identifiers, `RETURNING`, PostgreSQL type names, `spanner.*` functions and an `information_schema` whose booleans are `YES`/`NO` strings.

Below the dialect the difference is small. Backends never build SQL: they run the text and the parameters they get. The client takes parameters under the keys `p1`, `p2` for `$1`, `$2`, and needs a type annotation (`PG_NUMERIC`, `PG_JSONB`) for the two types PostgreSQL names differently.

## Decision

1. **One setting, `DatabaseConfig.dialect`**, `"googlesql"` (default) or `"postgresql"`. It reaches the backends, the DB-API and the SQLAlchemy dialect, and it is part of the key that shares a backend among connections.
2. **The URL picks it** with `?dialect=postgresql`. `SpannerDialect.get_dialect_cls` returns `SpannerPGDialect` for such a URL, and an engine refuses a URL for the other dialect.
3. **`SpannerPGDialect` is a subclass of `SpannerDialect` with the same dialect name, `spanner`.** The `spanner_*` table, index and column options, `force_index`, `statement_hint` and `@compiles(..., "spanner")` keep working in both.
4. **The SQL compiler extends SQLAlchemy's `PGCompiler`.** It brings `RETURNING`, `ON CONFLICT`, `ILIKE`, regular expressions and PostgreSQL literals, and `SpannerPGSQLCompiler` overrides what Spanner rejects. The DDL compiler subclasses `SpannerDDLCompiler`, which keeps the validation of unique constraints, identity, foreign keys and vector indexes, and renders them as PostgreSQL DDL. The type compiler is its own, because Spanner rejects `integer`, `smallint` and `numeric(p, s)`.
5. **Parameters are positional and numbered**: the `numeric_dollar` paramstyle of SQLAlchemy 2.1. The DB-API turns a sequence into `{"p1": ..., "pN": ...}`, and `do_set_input_sizes` keys the declared types the same way. The dialect checks the database dialect on its first connection, with a query valid in both.
6. **Typing follows the dialect.** `params.prepare_params` takes the dialect and annotates `Decimal` and mappings as `PG_NUMERIC` and `PG_JSONB`; `spanner_param_type` does the same for declared column types.
7. **Reflection keeps its queries.** `SpannerReflectionMixin` gets class-level hooks for what differs: the schema, array membership, the `YES`/`NO` flags, the sequence columns, the vector index type and the type and row deletion parsers. PostgreSQL folds the upper-case names in the queries to the lower-case ones it stores.
8. **`force_index` stores the raw index name** and each compiler quotes it with its own identifier preparer, so invariant 4 holds in both dialects.

## Alternatives considered

### A separate URL scheme, such as `spanner-pg+aiospanner`

- Pros: the dialect is explicit in the scheme.
- Cons: a second entry point and a second dialect name, so every `spanner` dialect option, hint and `@compiles` hook would need a duplicate.
- Rejected: a query parameter selects the variant and leaves everything else in one place.

### Detect the dialect from the database

- Pros: nothing to configure.
- Cons: the dialect must be known before the first statement is compiled, and detecting it needs a connection and a query before the engine exists.
- Rejected: the setting is explicit, and the first connection verifies it instead.

### A SQL compiler written from scratch

- Pros: no dependence on `PGCompiler`.
- Cons: `RETURNING`, `ON CONFLICT`, JSON operators, literals and sequences would be reimplemented and then maintained.
- Rejected: the subclass overrides only what Spanner rejects, and its dependence on SQLAlchemy internals is listed in `ARCHITECTURE.md`.

## Findings from the emulator

Checked against emulator 1.5.59. Each is covered by a test, unless it says otherwise.

- `database_options` reports `POSTGRESQL` or `GOOGLE_STANDARD_SQL`, which makes the connect-time check possible.
- A bound `OFFSET` parameter needs a `LIMIT`, so a lone offset is rendered as a literal when the statement executes.
- A plain `json` parameter fails with "Unsupported GoogleSQL Type: JSON"; the `PG_JSONB` and `PG_NUMERIC` annotations are required.
- `random()` and `char_length()` are not supported, and `length()` is. `LIMIT ALL` and `WHERE` without `FROM` fail.
- `ON CONFLICT` targets the primary key. `UPDATE` and `DELETE` need a `WHERE`.
- An interleaved child's primary key starts with the parent's key columns, with the same names.
- `ttl` is a keyword and cannot name a table unquoted.
- The default schema is `public`. A vector column reports `ARRAY<FLOAT32>(vector_length=>3)`.
- Every index reports `is_null_filtered = 'NO'`, and a row deletion policy reads back normalized (`30 days` is `4 WEEKS 2 DAYS`).
- Not covered by a running test: `USING scann` and `WITH (...)` indexes and the `spanner.approx_*` functions are rejected, so they are checked by compile tests only. The statement hint `OPTIMIZER_VERSION` is also rejected. *Update, 2026-12-09: emulator 1.5.60 accepts the indexes and the functions, without enforcing the rules of an approximate search, and `tests/integration/test_pg_sqlalchemy.py` runs them.*

## Consequences

- A change to type or SQL rendering has two compilers to update, and the dialect-independent validation lives once in `SpannerDDLCompiler`.
- Positional `insertmanyvalues` repeats the whole input-size list for each row, while parameters outside `VALUES` appear once ahead of the rows. `SpannerPGDialect._deliver_insertmanyvalues_batches` rebuilds that list, and `tests/unit/test_pg_insertmanyvalues.py` fails if SQLAlchemy changes the layout.
- The vector index DDL and the approximate distance functions are unproven against Spanner, and `get_vector_indexes()` depends on an index type name that no running database confirmed. They are the first things to check on a real PostgreSQL-dialect database. *Update, 2026-12-09: `tests/cloud/test_cloud_postgresql.py` creates `USING scann` indexes, reflects them as type `ScaNN` and runs `spanner.approx_cosine_distance` on an Enterprise edition instance.*
