# Async DB-API

`aiospanner.dbapi` is the driver under the SQLAlchemy dialect: a [PEP 249](https://peps.python.org/pep-0249/) connection and cursor whose methods are coroutines. Use it when another library wants a DB-API connection, or when you build your own layer on Spanner. For application code, the SQLAlchemy dialect, which the [tutorial](../tutorial/index.md) teaches, or the [data API](data-api.md) give you more with less code: the DB-API has no retry helper, no mutations and no streaming.

## Connect and run statements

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

## Write parameters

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

## Understand how a connection runs statements

A new connection is in transactional mode, like every PEP 249 connection: the first statement begins a read-write transaction, and nothing is written until `commit()`.

| Mode | Queries | DML | DDL |
|---|---|---|---|
| Transactional (default) | In the read-write transaction, with locks | In the read-write transaction | Collected, and applied in one operation at `commit()` or before the next statement that is not DDL |
| `read_only = True` | In one read-only snapshot, without locks, until `commit()` or `rollback()` | Raises `ProgrammingError` | Raises `ProgrammingError` |
| `autocommit = True` | Each one a single read without locks | Each statement its own transaction, retried when Spanner aborts it | Applied at once, statement by statement |

A DDL string can hold several statements separated by semicolons. Spanner cannot apply DDL and DML in one transaction, so DDL after DML fails with `ProgrammingError` when the DDL would be applied, and the collected DDL is discarded. Commit the DML first. `await conn.flush_ddl()` applies collected DDL immediately.

`executemany` of a DML statement without `THEN RETURN` sends the rows as batch DML, 500 statements per round trip; other statements run once per parameter set.

## Reference: connection and cursor

`AsyncConnection` attributes, which you set between transactions:

| Attribute | Value |
|---|---|
| `autocommit` | `True` or `False` (default) |
| `read_only` | `True` or `False` (default) |
| `staleness` | A `ReadOptions`, a dict of its staleness fields, or `None` (strong reads) |
| `isolation_level` | `"serializable"`, `"repeatable_read"` or `None` (Spanner's default, serializable) |
| `autocommit_dml_mode` | `"transactional"` (default) or `"partitioned_non_atomic"`; see [partitioned DML](isolation.md#update-or-delete-a-whole-table) |
| `request_priority` | `"low"`, `"medium"`, `"high"` or `None` |
| `transaction_tag` | Tag of the next read-write transactions |
| `retry_of` | `transaction_id` of an aborted transaction that the next one retries |
| `in_transaction` | Read-only: whether a transaction, snapshot or DDL batch is pending |
| `backend` | Read-only: the backend the connection runs on |
| `dialect` | Read-only: `"googlesql"` or `"postgresql"`, the dialect of the database |

Changing `autocommit` or `read_only` while a transaction is pending raises `ProgrammingError`.

`AsyncConnection` methods: `cursor()`, `await commit()`, `await rollback()`, `await flush_ddl()`, `await close()` (rolls back and releases the backend; safe to call twice) and `terminate()`, which marks the connection closed without awaiting, for code that cannot await. `async with conn:` closes the connection when the block ends; it does not commit.

`AsyncCursor` members:

| Member | Use |
|---|---|
| `await execute(sql, params)` | Run one statement. The whole result is fetched at once. |
| `await executemany(sql, seq_of_params)` | Run a statement once per mapping (or, on a PostgreSQL-dialect database, per sequence) |
| `await fetchone()`, `await fetchmany(size)`, `await fetchall()` | Read the fetched rows as tuples |
| `description` | One tuple per column, with the name first and the Spanner type code second; `None` after DML |
| `rowcount` | Rows changed by DML, or rows returned by a query |
| `await setinputsizes(types)` | Declare parameter types for the next statement |
| `request_tag` | Tag for the next statement |
| `single_use_read` | Run the next query in its own read-only transaction, outside the open one |

The module also has the PEP 249 globals (`apilevel = "2.0"`, `threadsafety = 1`, `paramstyle = "named"`), the type objects `STRING`, `BINARY`, `NUMBER`, `DATETIME` and `ROWID`, and the [exception classes](errors.md). `threadsafety = 1` means threads may share the module but not connections.

## Retry an aborted transaction

When Spanner aborts the transaction, the statement or `commit()` raises `TransactionAbortedError`, and every later statement raises it again until you call `rollback()`. Roll back, set `retry_of` to the error's `transaction_id`, and run the whole unit of work again:

```python
from aiospanner.dbapi import TransactionAbortedError

while True:
    try:
        await cur.execute(
            "UPDATE labels SET name = @name WHERE id = @id", {"name": "Verve Records", "id": 3}
        )
        await conn.commit()
        break
    except TransactionAbortedError as error:
        await conn.rollback()
        conn.retry_of = error.transaction_id  # the retry gets a higher lock priority
```

`retry_of` is cleared when the next transaction ends, whether it used it or not. [ADR-0002](../decisions/0002-retry-priority.md) explains why the link is explicit.
