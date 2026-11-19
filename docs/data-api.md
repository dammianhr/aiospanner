# Data API

`aiospanner.Database` gives you Spanner without an ORM: queries, transactions, and the bulk operations that SQL is a poor fit for. Use it for loading and deleting many rows, partitioned DML and schema changes. You can use it alone or next to a SQLAlchemy engine.

## Open a database

```python
from aiospanner import Database

async with Database.from_path(
    "projects/my-project/instances/my-instance/databases/my-database"
) as db:
    await db.ping()
```

Leaving the block closes the client. For a long-lived object, call `await db.open()` at startup and `await db.close()` at shutdown.

`from_path` takes these options:

| Option | Use |
|---|---|
| `backend` | `"native"` (default) uses the asyncio client of `google-cloud-spanner`, which Google marks experimental. `"threaded"` runs the stable synchronous client in a thread pool. |
| `credentials` | Explicit `google.auth` credentials. Without it, the client uses Application Default Credentials. |
| `emulator_host` | `host:port` of the Spanner emulator. Defaults to the `SPANNER_EMULATOR_HOST` environment variable. |
| `database_role` | A fine-grained access control role. |
| `max_workers` | Size of the thread pool of the threaded backend. |
| `client_options` | Extra keyword arguments for the Spanner client. |

## Query

Parameters are named and written `@name` in the SQL:

```python
rows = await db.execute(
    "SELECT id, name FROM singers WHERE name > @low ORDER BY name", {"low": "J"}
)
print(rows.keys)  # ['id', 'name']
print(rows.mappings())  # [{'id': ..., 'name': 'Joan'}, ...]
print(rows.scalars())  # the first column of every row
```

`execute` reads the whole result into memory. For a large result, stream it and close the stream when you stop early:

```python
import contextlib

async with contextlib.aclosing(db.stream("SELECT name FROM singers")) as names:
    async for (name,) in names:
        ...
```

Each of these calls is a single read without locks. `BYTES` values come back as `bytes` and `JSON` values as plain `dict`, `list` and scalars.

Parameter types are inferred from the Python values, and Spanner infers the type of `None` and of an empty list from the statement. Declare a type when the inferred one is wrong. The common case is a vector: a list of Python floats is sent as `ARRAY<FLOAT64>`, which Spanner does not accept where it expects `ARRAY<FLOAT32>`.

```python
from google.cloud.spanner_v1 import param_types

nearest = await db.execute(
    "SELECT id FROM docs ORDER BY COSINE_DISTANCE(embedding, @query) LIMIT 5",
    {"query": [0.9, 0.1, 0.0]},
    param_types={"query": param_types.Array(param_types.FLOAT32)},
)
```

A numpy array of `float32` needs no declaration.

A declared type also converts numbers of the other kind, which Spanner would reject: an `int` declared `FLOAT64` or `FLOAT32` is sent as a float, and a `float` declared `NUMERIC` as a `Decimal` rounded half away from zero to 9 decimal places from the float's shortest decimal representation, which can differ from `CAST(x AS NUMERIC)` in the last digit. Arrays of those types convert their elements the same way. Pass a `Decimal` to get exact values, or an error instead of rounding.

### Read several things at one point in time

```python
async with db.snapshot() as snapshot:
    count = (await snapshot.execute_sql("SELECT COUNT(*) FROM singers")).scalar()
    names = (await snapshot.execute_sql("SELECT name FROM singers")).scalars()
```

Both queries see the same data, whatever is written in between. Pass `ReadOptions(exact_staleness=...)` to read in the past.

## Change data in a transaction

`run_in_transaction` runs your function in a read-write transaction, commits it and runs it again when Spanner aborts the transaction:

```python
from aiospanner import ReadWriteTransaction


async def rename(txn: ReadWriteTransaction) -> int:
    return await txn.execute_update(
        "UPDATE singers SET name = @new WHERE name = @old", {"new": "Mary S.", "old": "Mary"}
    )


changed = await db.run_in_transaction(rename)
```

The function can run more than once, so it must not have effects outside the database, and it must not commit. Retries stop after `timeout` seconds, 120 by default.

When you cannot express the work as a function, use `db.transaction()`. It commits on exit and rolls back on an error, but it does not retry: an abort raises `TransactionAbortedError`.

```python
async with db.transaction() as txn:
    await txn.execute_update("UPDATE singers SET name = 'Joan B.' WHERE name = 'Joan'")
```

Inside a transaction, `execute_sql` runs queries and DML with `THEN RETURN`, `execute_update` runs DML and returns the row count, and `batch_update` sends several DML statements in one round trip.

## Write rows with mutations

A mutation writes rows at commit time without reading first. It is the fastest way to load data:

```python
import uuid

result = await db.insert_or_update(
    "singers", ["id", "name"], [(uuid.uuid4(), "Mary"), (uuid.uuid4(), "Joan")]
)
print(result.rows, result.commits)
```

`insert` fails if a row exists, `update` fails if it does not, `insert_or_update` does either, and `replace` deletes and re-inserts. `delete` takes primary keys.

### Large writes are split into several commits

Spanner accepts at most 80,000 mutations and 100 MiB per commit, and each column value counts as one mutation; see [Quotas and limits](https://cloud.google.com/spanner/quotas#limits-for-creating-reading-updating-and-deleting-data). aiospanner splits a large write into commits that stay under those limits. Two consequences:

- **Declare your indexes.** Every secondary index entry a row touches also counts as a mutation, and the split cannot see your schema. Tell it:

    ```python
    from aiospanner import BatchLimits

    columns = ["id", "name"]
    rows = [(uuid.uuid4(), f"singer {number}") for number in range(100_000)]
    await db.insert("singers", columns, rows, limits=BatchLimits(index_mutations_per_row=2))
    ```

- **The write as a whole is not atomic.** Each commit is. To require a single commit, pass `atomic=True` to `insert`, `update`, `insert_or_update` or `replace`: the call raises `ValueError` instead of splitting. `delete` has no such option.

Pass `concurrency=4` to send four commits at a time.

### When a commit fails

No further commit starts, and the ones already sent finish. The error tells you what was written:

```python
from aiospanner import IntegrityError

try:
    await db.insert("singers", columns, rows)
except IntegrityError as error:
    partial = error.partial_result
    if partial is not None:
        print(f"{partial.rows} rows were written in {partial.commits} commits")
    raise
```

`partial_result` is `None` when the write needed one commit, because then nothing was written. With `concurrency` above 1, the commits that were applied are not necessarily the first ones. To resume a failed load without tracking which rows went in, write with `insert_or_update` and run the whole load again.

## Load unrelated rows with BatchWrite

`batch_write` sends groups of mutations that Spanner commits independently and in any order. It suits high-volume loads of rows that do not depend on each other.

```python
from aiospanner import Mutation

groups = [
    [Mutation.insert_or_update("singers", ["id", "name"], [(uuid.uuid4(), "Nina")])],
    [Mutation.insert_or_update("singers", ["id", "name"], [(uuid.uuid4(), "Ella")])],
]
results = await db.batch_write(groups)
```

!!! warning "Groups can be applied more than once"
    `BatchWrite` has no replay protection: Spanner may apply a group twice. Use `insert_or_update` or `replace`, never `insert`, which fails on the second application. See [the limitations of batch write](https://cloud.google.com/spanner/docs/batch-write#limitations).

Each group is atomic, but some groups can fail while others commit. By default the call raises `DatabaseError` naming the failed groups. Pass `raise_on_error=False` to inspect every result yourself.

## Update or delete a whole table

Partitioned DML runs an `UPDATE` or `DELETE` over a table of any size without hitting the mutation limit:

```python
import datetime as dt

cutoff = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
deleted = await db.execute_partitioned_dml(
    "DELETE FROM events WHERE created < @cutoff", {"cutoff": cutoff}
)
```

It is not atomic across the table, and Spanner can apply the statement to a row more than once, so write statements that give the same result when repeated. The returned count is a lower bound. `INSERT` is not allowed. See [Partitioned DML](https://cloud.google.com/spanner/docs/dml-partitioned).

## Change the schema

```python
await db.update_ddl(
    [
        "CREATE TABLE albums (id INT64 NOT NULL, title STRING(MAX)) PRIMARY KEY (id)",
        "CREATE INDEX albums_by_title ON albums (title)",
    ]
)
```

The call waits until Spanner finishes. Send related statements together: one call is one schema change. If a statement fails, the ones before it can stay applied.

## Handle errors

Every error that comes from the database is a subclass of `aiospanner.Error` and keeps the original exception of the client as `__cause__`. Invalid configuration raises `ConfigurationError` and invalid arguments raise `ValueError`; neither is an `Error`.

| Exception | Raised for |
|---|---|
| `IntegrityError` | Duplicate primary key, unique index, foreign key, check constraint or `NOT NULL` violation |
| `DataError` | A value out of range or longer than its column |
| `ProgrammingError` | Invalid SQL, an unknown table or column, an `update` of a row that does not exist, permission denied |
| `TransactionAbortedError` | Spanner aborted the read-write transaction; run the whole unit of work again |
| `OperationalError` | Spanner is unavailable, a deadline passed, a quota is exhausted, or `google.auth` failed, such as when no credentials are found at `open()` (set up Application Default Credentials or pass `credentials`) |
| `NotSupportedError` | Spanner does not support the operation |
| `InternalError` | Spanner reported an internal error |
| `InterfaceError` | Wrong use of the API: a backend that is not open, a transaction that already ended |

`TransactionAbortedError` is a subclass of `OperationalError`, so catch it first.
