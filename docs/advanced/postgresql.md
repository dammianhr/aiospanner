---
title: "Cloud Spanner PostgreSQL dialect with async SQLAlchemy"
description: "Use Cloud Spanner databases with the PostgreSQL interface from async SQLAlchemy, the DB-API and the data API, with ?dialect=postgresql."
---

# PostgreSQL-dialect databases

Cloud Spanner can create a database with the PostgreSQL interface instead of GoogleSQL. aiospanner supports both, in every layer: the SQLAlchemy dialect, the DB-API and the data API. The two dialects differ in SQL syntax, types and parameters, so you tell aiospanner which one the database uses.

## Choose the dialect { #choose-the-dialect }

Add `dialect=postgresql` to the URL:

```python
from sqlalchemy.ext.asyncio import create_async_engine

engine = create_async_engine(
    "spanner+aiospanner:///projects/p/instances/i/databases/d?dialect=postgresql"
)
```

The other layers take the same option:

```python
from aiospanner import Database, dbapi

database = Database.from_path("projects/p/instances/i/databases/d", dialect="postgresql")
connection = await dbapi.connect(path="projects/p/instances/i/databases/d", dialect="postgresql")
```

The default is `googlesql`. On the first connection the dialect reads `information_schema.database_options` and raises `ArgumentError` if the database speaks the other dialect, so a wrong URL fails with a message that names the fix instead of a syntax error on the first statement. A role that cannot read that table skips the check.

## Query parameters { #query-parameters }

Spanner's PostgreSQL interface names parameters `$1`, `$2`, and so on, and the client takes their values under the keys `p1`, `p2`. SQLAlchemy handles this for you. At the DB-API and data API you write it yourself:

```python
await database.execute("SELECT * FROM users WHERE id = $1", {"p1": 7})

cursor = connection.cursor()
await cursor.execute("INSERT INTO users (id, name) VALUES ($1, $2)", (7, "Ada"))
```

The DB-API cursor accepts a sequence (position 1 becomes `p1`) or a mapping keyed by `p1`, `p2`. A GoogleSQL cursor still accepts only a mapping.

aiospanner infers the Spanner type of each value, and for the types that PostgreSQL names differently it adds the annotation Spanner requires: a `Decimal` is sent as `PG_NUMERIC` and a `dict` as `PG_JSONB`. A `float` bound to a `numeric` parameter keeps all its digits instead of being rounded to scale 9. `numeric` in Spanner PostgreSQL holds 38 digits with scale 9 at most; pass a larger value as a `str`.

## Types { #types }

[Type mapping](../reference/types.md#column-types) lists the PostgreSQL-dialect type of every SQLAlchemy type, such as `bigint` for every integer, `timestamptz` for `DateTime` and `jsonb` for `JSON`.

`Time` raises `CompileError`: Spanner has no time-of-day type. `REAL` is `real`, a 4-byte float, and its parameters are sent as `FLOAT32` so that `r = 0.1` compares at the column's precision.

## Schema { #schema }

`metadata.create_all()` renders PostgreSQL DDL. The Spanner options keep their names:

```python
events = Table(
    "events",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("event_id", BigInteger, primary_key=True, autoincrement=False),
    Column("at", DateTime(timezone=True), nullable=False),
    spanner_interleave_in="users",
    spanner_interleave_on_delete_cascade=True,
    spanner_row_deletion_policy=("at", 30),
)
```

This renders `INTERLEAVE IN PARENT users ON DELETE CASCADE` and `TTL INTERVAL '30 days' ON at`. [Schema options](../reference/schema-options.md) lists what every `spanner_*` option renders on each dialect. Three more differences from GoogleSQL:

- Unique constraints become a unique index with a `WHERE column IS NOT NULL` filter, which is how PostgreSQL-dialect Spanner expresses a null-filtered index.
- `Sequence` and identity columns render `BIT_REVERSED_POSITIVE`, with `START COUNTER WITH n` for a start value. `nextval('name')` reads a sequence.
- A computed column renders `GENERATED ALWAYS AS (...) STORED`, or `VIRTUAL` with `persisted=False`.

A PostgreSQL-dialect database takes no schema when it is created. `aiospanner.testing.create_database(ddl, dialect="postgresql")` creates it and then applies the statements with `update_ddl`, and you do the same when you create one by hand.

## SQL { #sql }

The dialect builds on SQLAlchemy's PostgreSQL compiler, so `RETURNING`, `ILIKE`, `%`, regular expressions and `ON CONFLICT` work as in PostgreSQL. Spanner's own limits apply:

- Upserts use `sqlalchemy.dialects.postgresql.insert(...).on_conflict_do_update(...)`. Spanner accepts only the primary key as the conflict target.
- `UPDATE` and `DELETE` without a filter get `WHERE true`, which Spanner requires.
- An `OFFSET` without a `LIMIT` is rendered into the SQL text, because Spanner rejects a bound `OFFSET` parameter in a query with no `LIMIT`.
- `func.random()` raises `CompileError`, and `func.char_length()` renders `length()`.
- `with_for_update()` renders `FOR UPDATE` and nothing more: Spanner has no `NOWAIT`, `SKIP LOCKED` or `OF`, so asking for one of them raises `CompileError`.
- `//` between integers renders `/`, which truncates toward zero: `-7 // 2` is `-3`.
- `force_index(select, table, "name")` renders `FROM t /*@ FORCE_INDEX=name */`, and `statement_hint(select, "HINT=value")` renders `/*@ HINT=value */` before the statement. The Spanner emulator implements only some statement hints, as it does on GoogleSQL databases; see [Add a statement hint](hints.md#add-a-statement-hint).

## Vector search { #vector-search }

`Vector`, the distance functions and the vector index options work as in [Vector search](../tutorial/vector-search.md), and compile to the PostgreSQL forms:

| GoogleSQL | PostgreSQL |
|---|---|
| `COSINE_DISTANCE(a, b)` | `spanner.cosine_distance(a, b)` |
| `APPROX_COSINE_DISTANCE(a, b, options => JSON '{...}')` | `spanner.approx_cosine_distance(a, b, options => '{...}'::jsonb)` |
| `CREATE VECTOR INDEX i ON t (c) STORING (s) OPTIONS (...)` | `CREATE INDEX i ON t USING scann (c) INCLUDE (s) WITH (...)` |

!!! note "On the emulator"
    The emulator accepts `USING scann` and the `spanner.approx_*` functions since version 1.5.60, and the integration tests create a vector index, reflect it and run approximate searches. It does not enforce the rules of an approximate search: it answers one with an exact search, even on a table with no vector index, without a `LIMIT` or with a second sort key. Recall and the `IS NOT NULL` filter that a null-filtered index needs are checked against an Enterprise edition instance in `tests/cloud/test_cloud_postgresql.py`. Emulator 1.5.59 and older reject both.

## Spanner Graph { #spanner-graph }

Spanner Graph is not available in the PostgreSQL dialect. `CreatePropertyGraph` and `DropPropertyGraph` raise `CompileError`, `op.create_property_graph()` and `op.drop_property_graph()` raise `CommandError`, `metadata.create_all()` raises `CompileError` for a `MetaData` that has graphs (other dialects, such as SQLite, skip them), `metadata.drop_all()` skips them because no graph can exist there, and the reflection methods return nothing and send no query, except `get_property_graph()`, which raises `NoSuchPropertyGraphError`. `gql()` and `graph_table()` are plain constructs and cannot refuse a dialect: a GQL query sent to a PostgreSQL-dialect database fails with the server's error. See [Graph schema](../tutorial/graph-schema.md).

## Reflection { #reflection }

`MetaData.reflect()` and the `Inspector` read `information_schema` with the same queries as for GoogleSQL, so columns, primary keys, foreign keys, check constraints, indexes, interleaving, row deletion policies, sequences and generated columns come back. PostgreSQL Spanner reports less in three places:

- It reports `IS_NULL_FILTERED` as `NO` for every index. A unique constraint created by the dialect comes back as a unique index, not as a unique constraint, and the `WHERE` of a partial index is not reflected.
- It normalizes a row deletion policy interval, so `30 days` reads back as `4 WEEKS 2 DAYS`. The dialect converts weeks and days to days, and leaves out a policy in other units.
- The emulator reports a vector column as `ARRAY<FLOAT32>(vector_length=>3)`. The dialect reads that form and `real[] vector length 3`.

`get_vector_indexes()` looks for indexes of type `ScaNN`, the type name Cloud Spanner and the emulator report. Emulator 1.5.59 and older cannot create a vector index.

## Related { #related }

- [Type mapping](../reference/types.md)
- [Schema options](../reference/schema-options.md)
- [Limits and unsupported features](limitations.md)
- [Versions and compatibility](../reference/compatibility.md)
