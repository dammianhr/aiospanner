---
title: "Async DB-API for Cloud Spanner"
description: "Use the async DB-API under aiospanner's SQLAlchemy dialect: PEP 249 connections and cursors with coroutine methods, parameters and transaction retries."
---

# Async DB-API

`aiospanner.dbapi` is the driver under the SQLAlchemy dialect: a [PEP 249](https://peps.python.org/pep-0249/) connection and cursor whose methods are coroutines. Use it when another library wants a DB-API connection, or when you build your own layer on Spanner. For application code, the SQLAlchemy dialect, which the [tutorial](../tutorial/index.md) teaches, or the [data API](data-api.md) give you more with less code: the DB-API has no retry helper, no mutations and no streaming.

## Connect and run statements { #connect-and-run-statements }

```python title="docs_src/advanced/dbapi_connect.py" hl_lines="11 18 26 30"
--8<-- "advanced/dbapi_connect.py"
```

It prints:

```text
3
['id', 'name']
[(2, 'Impulse!'), (3, 'Verve')]
```

`dbapi.connect` takes exactly one source:

| Argument | Use |
|---|---|
| `path` | A resource name. Keyword options, such as `backend`, `credentials` or `emulator_host`, complete the [`DatabaseConfig`](../reference/options.md). |
| `config` | A complete `DatabaseConfig`. Keyword options replace its fields. |
| `backend` | An open backend you own, such as `db.backend` of a `Database`. The connection never closes it, and it takes no other options. A string such as `"threaded"` is the backend option instead. |

With `path` or `config`, connections with equal settings in the same event loop share one backend, which closes with the last of them; see [Backends](backends.md#run-in-more-than-one-event-loop).

Passing no source or two raises `InterfaceError: pass exactly one of config, path or backend`. An unknown option also raises `InterfaceError`, and an invalid value, such as a malformed path, raises `ConfigurationError`.

## Write parameters { #write-parameters }

!!! warning "SQL is sent as written"
    `cursor.execute()` and `cursor.executemany()` send your SQL to Spanner as written. Pass values as `@name` parameters, never build the text from untrusted input, and check a table or column name that comes from a user against a fixed list of allowed names. See [SECURITY.md](https://github.com/dammianhr/aiospanner/blob/main/SECURITY.md).

The module's `paramstyle` is `"named"`, and parameters are written `@name` in the SQL, as GoogleSQL expects, not `:name`. Pass a mapping; a sequence of positional values raises `ProgrammingError`. On a PostgreSQL-dialect database (`dialect="postgresql"`) the parameters are `$1`, `$2` and a cursor takes a sequence, or a mapping keyed `p1`, `p2`: see [PostgreSQL-dialect databases](postgresql.md).

Types are inferred from the Python values. To declare them, call `setinputsizes` with a mapping of parameter names to `google.cloud.spanner_v1.param_types` values before `execute`; it applies to the next statement only:

```python
from google.cloud.spanner_v1 import param_types

await cur.setinputsizes({"query": param_types.Array(param_types.FLOAT32)})
await cur.execute(
    "SELECT title FROM albums ORDER BY COSINE_DISTANCE(embedding, @query) LIMIT 5",
    {"query": [0.85, 0.15, 0.05]},
)
```

## Understand how a connection runs statements { #understand-how-a-connection-runs-statements }

A new connection is in transactional mode, like every PEP 249 connection: the first statement begins a read-write transaction, and nothing is written until `commit()`.

| Mode | Queries | DML | DDL |
|---|---|---|---|
| Transactional (default) | In the read-write transaction, with locks | In the read-write transaction | Collected, and applied in one operation at `commit()` or before the next statement that is not DDL |
| `read_only = True` | In one read-only snapshot, without locks, until `commit()` or `rollback()` | Raises `ProgrammingError` | Raises `ProgrammingError` |
| `autocommit = True` | Each one a single read without locks | Each statement its own transaction, retried when Spanner aborts it | Applied at once, statement by statement |

A DDL string can hold several statements separated by semicolons. Spanner cannot apply DDL and DML in one transaction, so DDL after DML fails with `ProgrammingError` when the DDL would be applied, and the collected DDL is discarded. Commit the DML first. `await conn.flush_ddl()` applies collected DDL immediately.

`executemany` of a DML statement without `THEN RETURN` sends the rows as batch DML, 500 statements per round trip; other statements run once per parameter set.

## Connection and cursor behavior { #connection-and-cursor-behavior }

You set `autocommit`, `read_only`, `staleness`, `isolation_level`, `autocommit_dml_mode`, `request_priority`, `transaction_tag`, `retry_of` and `replay_commit` on the connection between transactions; changing `autocommit` or `read_only` while a transaction is pending raises `ProgrammingError`. `autocommit_dml_mode = "partitioned_non_atomic"` runs each autocommit DML statement without `THEN RETURN` as [partitioned DML](isolation.md#update-or-delete-a-whole-table). `in_transaction`, `backend` and `dialect` (`"googlesql"` or `"postgresql"`) are read-only. The [Async DB-API reference](../reference/dbapi.md) lists every attribute and method.

`async with conn:` closes the connection when the block ends; it does not commit. `close()` rolls back and releases the backend, and is safe to call twice. `terminate()` marks the connection closed without awaiting, for code that cannot await.

A cursor fetches the whole result when you call `execute()`, and `fetchone()`, `fetchmany()` and `fetchall()` read it as tuples. `description` has one tuple per column, with the name first and the Spanner type code second, and is `None` after DML. `rowcount` is the number of rows a DML statement changed, or the number a query returned. `await setinputsizes(types)` declares parameter types for the next statement. Set `request_tag` or `single_use_read` on the cursor before the statement they apply to; `single_use_read` runs the next query as a single read outside the open transaction.

The module also has the PEP 249 globals (`apilevel = "2.0"`, `threadsafety = 1`, `paramstyle = "named"`), the type objects `STRING`, `BINARY`, `NUMBER`, `DATETIME` and `ROWID`, the constructors `Date`, `Time`, `Timestamp`, `Binary`, `DateFromTicks`, `TimeFromTicks` and `TimestampFromTicks`, and the [exception classes](errors.md). `Timestamp` is `datetime.datetime` and a value without a time zone is sent as UTC; the `...FromTicks` functions read seconds since the epoch as UTC. Spanner has no `TIME` type, so `Time` exists for PEP 249 but its values cannot be bound; store a time of day as a string or an integer. `threadsafety = 1` means threads may share the module but not connections.

## Retry an aborted transaction { #retry-an-aborted-transaction }

When Spanner aborts the transaction, the statement or `commit()` raises `TransactionAbortedError`, and every later statement raises it again until you call `rollback()`. The one exception is the first read-write statement after the connection applied DDL: Cloud Spanner can abort the first transaction after a schema change, so when that statement opened its transaction the connection retries it once by itself. If the commit of that transaction aborts and it ran only DML without `THEN RETURN`, the connection runs those statements again once in a new transaction, and commits only if each one affects the same number of rows as it reported the first time; if one differs, the original `TransactionAbortedError` reaches you. A transaction that read rows is not replayed. Set `replay_commit = False` when your own retry loop counts the attempts; `run_transaction` does. Roll back, set `retry_of` to the error's `transaction_id`, and run the whole unit of work again:

```python title="docs_src/advanced/dbapi_retry.py" hl_lines="25-35"
--8<-- "advanced/dbapi_retry.py"
```

It prints:

```text
[('Verve Records',)]
```

`retry_of` is cleared when the next transaction ends, whether it used it or not. [ADR-0002](../decisions/0002-retry-priority.md) explains why the link is explicit.

## Related { #related }

- [Async DB-API reference](../reference/dbapi.md)
- [Isolation, autocommit and partitioned DML](isolation.md)
- [Errors](errors.md)
- [Choose an API](../learn/index.md#choose-an-api)
