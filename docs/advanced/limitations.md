---
description: "What the aiospanner dialect does not support, the Cloud Spanner behaviors that differ from other databases and where the emulator differs from Cloud Spanner."
---

# Limits and unsupported features

This page lists what the dialect does not support, the Spanner behaviors that differ from other databases, and where the emulator behaves differently from Cloud Spanner. Check it before you port code from another database.

## Features the dialect does not support { #features-the-dialect-does-not-support }

| Feature | What happens | Instead |
|---|---|---|
| Savepoints (`begin_nested()`) | Spanner rejects `SAVEPOINT` with a syntax error, raised as `ProgrammingError` | Split the work into separate transactions |
| Named schemas | Only tables of the default schema are created and reflected. Cloud Spanner accepts a property graph in a named schema, but a `PropertyGraph` over such a table raises `ArgumentError` and reflection reads the default schema only | Prefix table names |
| `TIME` and `INTERVAL` columns | `CompileError`: Spanner has neither type | `TIMESTAMP`, `STRING`, or an `INT64` count of seconds |
| Comments on tables and columns | `create_all` leaves out `comment=`; an explicit `SetTableComment` or `SetColumnComment` raises `CompileError` | Keep descriptions in your models or docs |
| `ON UPDATE` on foreign keys | `CompileError`; `ON DELETE CASCADE` and `NO ACTION` work | Update child rows yourself |
| Deferrable constraints | `CompileError` | None |
| `NOWAIT`, `SKIP LOCKED`, `OF`, `read` and `key_share` on `with_for_update()` | `CompileError`: only a plain `FOR UPDATE` is sent | Use `with_for_update()` with no options |
| Server-side cursors: `AsyncConnection.stream()`, `AsyncSession.stream()` | `InvalidRequestError`; every result is fetched at once | `Database.stream` from the [data API](data-api.md#stream-a-large-result), or `LIMIT` with keyset pagination |
| Change stream queries | `NotSupportedError` | None |
| Autogenerate of property graphs | Checked on one Cloud Spanner run for the forms of the contract tests: reflection and autogenerate agree with the declarations. Cloud Spanner's description differs from the emulator's in details (the alias as element `name`, the options), so a graph that uses other forms may differ in how an expression is written | Check the generated migration; `include_object` with `type_="property_graph"` leaves graphs out |
| Dropping or retyping a table or column that a property graph uses | `CommandError` from `op.drop_table`, `op.drop_column` and `op.alter_column` (Cloud Spanner rejects the statement, the emulator aborts: [emulator#429](https://github.com/GoogleCloudPlatform/cloud-spanner-emulator/issues/429)) | `op.drop_property_graph` first; autogenerate writes it |
| Aliases and options of a reflected property graph | Cloud Spanner reports `AS alias` as the element `name` and the graph, label and property options in the metadata; the emulator reports none of them. `from_reflected()` uses a reported `name`, else recovers the alias from the edges when it can. Reflection reads the graph options, the description and synonyms of a label and the description of a property | Keep the declaration in your models |
| `OPTIONS (description, synonyms)` on labels and properties, graphs in named schemas | `DefaultLabel(description=, synonyms=)` and `Described()` render them, because Cloud Spanner accepts `OPTIONS` after `DEFAULT LABEL` and on a property, not after `LABEL name`. The emulator rejects every form. | Leave the options out on the emulator |
| Spanner Graph on PostgreSQL-dialect databases | The server rejects the statements | Use a GoogleSQL database |
| A graph element as a `GRAPH_TABLE` column | Cannot be declared with scalar columns; Cloud Spanner accepts `RETURN n` inside `GRAPH_TABLE` and selecting `n.name` outside it in plain SQL, but not a bare `SELECT n` | Return its properties, or `SAFE_TO_JSON(n)` as `JSON` |
| Graph algorithms (preview) | Only on Cloud Spanner Enterprise, with `EXPORT DATA`. The default SQLAlchemy connection is a read-write transaction, where Cloud rejects `EXPORT DATA` | Run it with `Database.execute()` or on a connection with `read_only=True` or `isolation_level="AUTOCOMMIT"` |
| Reflection under a database role | `INFORMATION_SCHEMA.PROPERTY_GRAPHS` lists a graph only for a role that holds `spanner_info_reader`, so autogenerate under another role proposes `add_property_graph` for a graph that exists | `GRANT ROLE spanner_info_reader TO ROLE ...`, or run migrations with a role that has it |

## Integrations { #integrations }

Beyond the dialect: `aiospanner.fastapi` covers the lifespan, the session dependencies and the error handlers; it reads no settings, creates no tables and adds no routes or middleware, as [FastAPI integration](fastapi.md) explains. Alembic is supported: see [Migrations with Alembic](alembic.md), which also lists the operations Spanner cannot do.

## Spanner behaviors that surprise { #spanner-behaviors-that-surprise }

- **Reads in a read-write transaction take locks.** A plain connection or session opens a read-write transaction even for `SELECT`. Use `read_only=True` or `AUTOCOMMIT` for work that only reads; see the tutorial's [read-only chapter](../tutorial/reads.md).
- **Spanner aborts transactions to resolve conflicts** and expects you to run them again. Use `run_transaction`; see [Errors](errors.md#operationalerror-wrapping-transactionabortederror).
- **DDL and DML cannot share a transaction.** DDL in a transaction is collected and applied in one schema change; DDL after DML raises `ProgrammingError`. A rollback does not undo DDL that was already applied.
- **A commit holds at most 80,000 mutations.** Each column value written counts as one, and so does each index entry. Large loads go through the data API, which splits them; table-wide changes go through [partitioned DML](isolation.md#update-or-delete-a-whole-table).
- **A request is capped at 10 MiB.** A multi-row `INSERT` sends at most 950 parameters per statement, so rows of large vectors can still exceed the cap: 475 rows of a 3,072-dimension `FLOAT64` embedding take about 16 MB. Lower `insertmanyvalues_page_size` on the engine for such tables, or load them through the data API.
- **`OFFSET` needs a `LIMIT`.** The dialect adds `LIMIT 4611686018427387904` (2^62) when a statement has only an offset: Cloud Spanner adds the limit and the offset, so the largest `INT64` would overflow. On PostgreSQL-dialect databases the dialect renders the offset as a literal instead; see [PostgreSQL-dialect databases](postgresql.md). In text SQL and the data API, write a `LIMIT` yourself.
- **`UPDATE` and `DELETE` need a `WHERE`.** The dialect adds `WHERE TRUE` to statements without one. In text SQL, write it yourself.
- **Untyped float arrays are `FLOAT64`.** A list of Python floats with no declared type, in `text()` SQL or a data API call, is sent as `ARRAY<FLOAT64>`, which Spanner rejects for a `FLOAT32` vector column. Declare the type: a `bindparam` with `type_=Vector(n)` in `text()` SQL, or `param_types.Array(param_types.FLOAT32)` in the data API. Statements built from a `Vector` column carry the type already. `Connection.exec_driver_sql()` has no `bindparam`, so it always infers.
- **Spanner has no unique constraints.** A `UniqueConstraint` becomes a `UNIQUE NULL_FILTERED` index which, like a SQL unique constraint, allows several rows with `NULL`.
- **`NULL` and unique indexes.** A `UniqueConstraint` or `Column(unique=True)` allows several rows with `NULL`, because it is a `UNIQUE NULL_FILTERED` index. `Index(..., unique=True)`, and so `Column(unique=True, index=True)`, which SQLAlchemy turns into an `Index`, is a plain `UNIQUE` index where `NULL` counts as a value: a second row with `NULL` is rejected. Add `spanner_null_filtered=True` to the `Index` to allow several `NULL` rows.
- **`//` rounds down, as in Python.** Spanner's `DIV` truncates toward zero, so the dialect renders integer `//` as `DIV` minus one when the division is inexact and the signs differ: `-7 // 2` is `-4`. Raw `DIV(...)` in `text()` SQL still truncates. On PostgreSQL-dialect databases `//` between integers still truncates toward zero. Each operand appears three times in the SQL, so a volatile one, such as a sequence value, is evaluated each time.
- **`NUMERIC` takes 9 decimals.** Binding a `Decimal` with more significant decimals, or a `NaN` or infinite one, raises `DataError` before the statement is sent. This includes data API writes to a PostgreSQL-dialect database, where the `Decimal` is not typed `PG_NUMERIC`: pass it as `str` there. Round it first; trailing zeros are dropped for you.
- **Sequential keys concentrate writes.** Spanner divides tables by key range, so an increasing key sends every insert to the same key range. Use UUIDs or a bit-reversed sequence; see [Schema design best practices](https://cloud.google.com/spanner/docs/schema-design).

## APIs that take SQL as written { #apis-that-take-sql-as-written }

The dialect binds every value as a query parameter, but `text()`, `literal_column()`, hints, the data API's SQL methods, the `execute_sql()` family of transactions and the DB-API cursor send your text to Spanner as written. Never build that text from untrusted input; pass values as parameters. [Values and identifiers](../security.md#values-and-identifiers) lists every API and shows how to bind values and check names.

## Where the emulator differs from Cloud Spanner { #where-the-emulator-differs-from-cloud-spanner }

Test against the emulator, but know what it cannot tell you:

| Behavior | Emulator | Cloud Spanner |
|---|---|---|
| Conflicting read-write transactions | Aborts one of them at random: sometimes the one holding the lock, sometimes the one asking for it | Aborts by lock priority; a retry that names the aborted transaction gets a higher priority |
| Two transactions that write the same row without reading it | Aborts one of them | Commits both, one after the other: blind writes do not conflict |
| First read-write transaction after a schema change | Runs | Can abort with `Database schema probably changed during transaction`. The connection that applied the DDL retries its first read-write statement once, in a new transaction, and runs the DML of that transaction again once when its commit aborts, if it ran nothing that returns rows and each statement affects the same number of rows again; other connections need `run_transaction` |
| Aborted batch DML statement | Reported as an RPC error | Reported in the response body |
| Vector indexes and approximate searches | Accepted, and the query shape rules are enforced, but results say nothing about recall | Needs an Enterprise or Enterprise Plus edition instance |
| `pct_leaves_to_search` | Rejected | Accepted by vector indexes that support it |
| Statistics tables (`SPANNER_SYS`) | Missing | Available |
| `ORDER BY` inside GQL | Ignored on the emulator: rows come back in no order. Cloud Spanner honors it | On the emulator, sort the rows in Python, or in the enclosing SQL over `GRAPH_TABLE` |
| `WHERE` of the enclosing query on a column of `GRAPH_TABLE` | The emulator answers `Failed to find column`; it works in a CTE, a join condition or the `MATCH`. Cloud Spanner accepts it | On the emulator, filter in the `MATCH` or in a CTE. See [Graph queries](../tutorial/graph-queries.md#limits-of-graph-table) |
| Dropping or renaming a table that a property graph uses, or dropping an exposed column | Aborts the whole emulator process and loses every database in it | Drop the graph first. Cloud Spanner rejects these statements |
| Data | Kept in memory: restarting the emulator deletes every database | Persistent |
| Databases per instance | At most 100; a suite that creates one per test must drop them | Limited by Spanner's quotas |
| Bounded staleness (`max_staleness`, `min_read_timestamp`) | Returns the latest data | May return data up to the bound old |
| Statement hints | Implements only some, on GoogleSQL and PostgreSQL-dialect databases alike: it accepts `USE_ADDITIONAL_PARALLELISM`, `SCAN_METHOD` and `LOCK_SCANNED_RANGES`, and fails others, such as `OPTIMIZER_VERSION` and `OPTIMIZER_STATISTICS_PACKAGE`, with `Unsupported hint` | Accepts the hints its documentation lists |
| `USING scann` indexes and `spanner.approx_*` functions on PostgreSQL-dialect databases | Accepted since emulator 1.5.60; older versions reject them. The query shape rules are not enforced: an approximate search is answered with an exact one, even on a table with no vector index | Needs an Enterprise or Enterprise Plus edition instance, and the query shape rules are enforced |
| Authentication | None: aiospanner connects with anonymous credentials, so never load real data into it | Application Default Credentials or explicit credentials, plus IAM permissions |

Measure vector recall on Cloud Spanner with your own data; [Measure vector recall](../how-to/vector-recall.md) shows how. [Connect to Cloud Spanner](cloud.md) covers the move from the emulator.

## Related { #related }

- [Spanner for SQLAlchemy users](../learn/spanner.md)
- [Type mapping](../reference/types.md)
- [Versions and compatibility](../reference/compatibility.md)
- [Troubleshoot an error](../how-to/troubleshooting.md)
