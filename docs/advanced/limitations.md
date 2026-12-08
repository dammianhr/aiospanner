# Limits and unsupported features

This page lists what the dialect does not support, the Spanner behaviors that differ from other databases, and where the emulator behaves differently from Cloud Spanner. Check it before you port code from another database.

## Features the dialect does not support

| Feature | What happens | Instead |
|---|---|---|
| Savepoints (`begin_nested()`) | Spanner rejects `SAVEPOINT` with a syntax error, raised as `ProgrammingError` | Split the work into separate transactions |
| Named schemas | Only tables of the default schema are created and reflected | Prefix table names |
| `TIME` and `INTERVAL` columns | `CompileError`: Spanner has neither type | `TIMESTAMP`, `STRING`, or an `INT64` count of seconds |
| Comments on tables and columns | `create_all` leaves out `comment=`; an explicit `SetTableComment` or `SetColumnComment` raises `CompileError` | Keep descriptions in your models or docs |
| `ON UPDATE` on foreign keys | `CompileError`; `ON DELETE CASCADE` and `NO ACTION` work | Update child rows yourself |
| Deferrable constraints | `CompileError` | None |
| `NOWAIT`, `SKIP LOCKED` and `OF` on `SELECT ... FOR UPDATE` | Ignored: a plain `FOR UPDATE` is sent | None |
| Server-side cursors: `AsyncConnection.stream()`, `AsyncSession.stream()` | `InvalidRequestError`; every result is fetched at once | `Database.stream` from the [data API](data-api.md#stream-a-large-result), or `LIMIT` with keyset pagination |
| Change stream queries | `NotSupportedError` | None |

## Integrations aiospanner does not have

aiospanner has no FastAPI dependencies and no Alembic migration environment; the `fastapi` extra only installs FastAPI so that you can run the example app. For FastAPI, create the engine in the app's lifespan, as the tutorial's [web app chapter](../tutorial/web-app.md) shows.

## Spanner behaviors that surprise

- **Reads in a read-write transaction take locks.** A plain connection or session opens a read-write transaction even for `SELECT`. Use `read_only=True` or `AUTOCOMMIT` for work that only reads; see the tutorial's [read-only chapter](../tutorial/reads.md).
- **Spanner aborts transactions to resolve conflicts** and expects you to run them again. Use `run_transaction`; see [Errors](errors.md#operationalerror-wrapping-transactionabortederror).
- **DDL and DML cannot share a transaction.** DDL in a transaction is collected and applied in one schema change; DDL after DML raises `ProgrammingError`. A rollback does not undo DDL that was already applied.
- **A commit holds at most 80,000 mutations.** Each column value written counts as one, and so does each index entry. Large loads go through the data API, which splits them; table-wide changes go through [partitioned DML](isolation.md#update-or-delete-a-whole-table).
- **`OFFSET` needs a `LIMIT`.** The dialect adds `LIMIT 9223372036854775807` when a statement has only an offset. In text SQL and the data API, write a `LIMIT` yourself.
- **`UPDATE` and `DELETE` need a `WHERE`.** The dialect adds `WHERE TRUE` to statements without one. In text SQL, write it yourself.
- **Untyped float arrays are `FLOAT64`.** A list of Python floats in `text()` SQL or a data API call is sent as `ARRAY<FLOAT64>`, which Spanner rejects for a `FLOAT32` vector column. Declare the type: a `bindparam` with `type_=Vector(n)`, or `param_types.Array(param_types.FLOAT32)` in the data API. Statements built from a `Vector` column carry the type already.
- **Spanner has no unique constraints.** A `UniqueConstraint` becomes a `UNIQUE NULL_FILTERED` index which, like a SQL unique constraint, allows several rows with `NULL`.
- **Sequential keys concentrate writes.** Spanner divides tables by key range, so an increasing key sends every insert to the same key range. Use UUIDs or a bit-reversed sequence; see [Schema design best practices](https://cloud.google.com/spanner/docs/schema-design).

## APIs that take SQL as written

The dialect binds every value as a query parameter, but these APIs send your text to Spanner as written: `sqlalchemy.text()`, `literal_column()`, `Select.with_hint()`, `aiospanner.sqlalchemy.statement_hint()`, `Database.execute()`, `Database.stream()`, `Database.execute_partitioned_dml()`, `Database.update_ddl()`, `execute_sql()`, `execute_update()` and `batch_update()` of the transactions from `Database.transaction()`, `run_in_transaction()` and `snapshot()`, and the DB-API's `cursor.execute()` and `cursor.executemany()`. Never build their text from untrusted input; pass values as parameters (`@name`, or `$1`, `$2`... on PostgreSQL-dialect databases). Parameters cannot hold table or column names, so check a name that comes from a user against a fixed list of allowed names. See [SECURITY.md](https://github.com/dammianhr/aiospanner/blob/main/SECURITY.md).

## Where the emulator differs from Cloud Spanner

Test against the emulator, but know what it cannot tell you:

| Behavior | Emulator | Cloud Spanner |
|---|---|---|
| Conflicting read-write transactions | Aborts one of them at random: sometimes the one holding the lock, sometimes the one asking for it | Aborts by lock priority; a retry that names the aborted transaction gets a higher priority |
| Aborted batch DML statement | Reported as an RPC error | Reported in the response body |
| Vector indexes and approximate searches | Accepted, and the query shape rules are enforced, but results say nothing about recall | Needs an Enterprise or Enterprise Plus edition instance |
| `pct_leaves_to_search` | Rejected | Accepted by vector indexes that support it |
| Statistics tables (`SPANNER_SYS`) | Missing | Available |
| Data | Kept in memory: restarting the emulator deletes every database | Persistent |
| Databases per instance | At most 100; a suite that creates one per test must drop them | Limited by Spanner's quotas |
| Bounded staleness (`max_staleness`, `min_read_timestamp`) | Returns the latest data | May return data up to the bound old |
| Statement hints on PostgreSQL-dialect databases | Rejected | Accepted |
| `USING scann` indexes and `spanner.approx_*` functions on PostgreSQL-dialect databases | Rejected by emulator 1.5.59 | Accepted on Enterprise and Enterprise Plus editions |
| Authentication | None: aiospanner connects with anonymous credentials, so never load real data into it | Application Default Credentials or explicit credentials, plus IAM permissions |

Measure vector recall on Cloud Spanner with your own data; [Measure vector recall](../how-to/vector-recall.md) shows how. [Connect to Cloud Spanner](cloud.md) covers the move from the emulator.
