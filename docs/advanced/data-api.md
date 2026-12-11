---
title: "Cloud Spanner mutations, BatchWrite and partitioned DML in Python"
description: "Load data with mutations split under Spanner's commit limits, BatchWrite and partitioned DML from async Python."
---

# Data API in depth

`aiospanner.Database` runs SQL and mutations without an ORM. The tutorial's [data API chapter](../tutorial/data-api.md) shows how to open a database and load rows; this page covers the rest: result sets, streams, snapshots, transactions you control, how large writes are split, `BatchWrite`, partitioned DML and schema changes.

The examples are complete scripts. They read `DATABASE_URL`, a SQLAlchemy URL such as `spanner+aiospanner:///projects/my-project/instances/my-instance/databases/my-database?backend=native`, and take the resource name and the backend kind from it.

## Configure the Database { #configure-the-database }

`Database.from_path(path, **options)` builds an unopened database. Open it with `async with`, or call `await db.open()` at startup and `await db.close()` at shutdown.

The options are the fields of `DatabaseConfig`: `backend`, `dialect`, `emulator_host`, `database_role`, `max_workers`, `credentials` and `client_options`. [Configuration and execution options](../reference/configuration.md#connection-settings) lists their values and defaults.

An unknown option raises `TypeError`, and an invalid value, such as a malformed path or an unknown backend, raises `ConfigurationError`, before anything connects. `open()` raises `OperationalError` when no credentials are found; see [Errors](errors.md).

`await db.ping()` runs `SELECT 1`, to check at startup that the database is reachable and that you may read it.

## Read query results { #read-query-results }

!!! warning "SQL is sent as written"
    `execute`, `stream`, `execute_partitioned_dml`, `update_ddl`, and the `execute_sql`, `execute_update` and `batch_update` methods of transactions send your SQL to Spanner as written. Pass values as `@name` parameters, never build the text from untrusted input, and check a table or column name that comes from a user against a fixed list of allowed names. See [SECURITY.md](https://github.com/dammianhr/aiospanner/blob/main/SECURITY.md).

`execute` runs a query as a single read, a read-only transaction that takes no locks, and returns a `ResultSet` with every row in memory:

```python title="docs_src/advanced/data_api_reads.py" hl_lines="32-37"
--8<-- "advanced/data_api_reads.py"
```

It prints:

```text
['id', 'title']
[{'id': 1, 'title': 'Kind of Blue'}, {'id': 3, 'title': 'Blue Train'}]
[1, 3]
3
A Love Supreme
Kind of Blue
3 1958
```

A `ResultSet` gives you the rows in several shapes:

| Member | Returns |
|---|---|
| `keys` | The column names, in order |
| `rows`, or iterating the result | The rows as tuples |
| `mappings()` | The rows as dictionaries keyed by column name |
| `scalars()` | The first column of every row |
| `scalar()` | The first column of the first row, or `None` when there are no rows |
| `len(result)` | The number of rows |
| `row_count` | Rows changed by a DML statement; `None` for queries |

Values come back as plain Python, such as `NUMERIC` as `Decimal` and `TIMESTAMP` as a `datetime` in UTC: see [Type mapping](../reference/types.md#values-read-back).

### Stream a large result { #stream-a-large-result }

`stream` returns an async iterator of row tuples and keeps only part of the result in memory. It holds a read-only snapshot open until you exhaust it or close it. Wrap it in `contextlib.aclosing()`, as above, so that leaving the loop early, by `break` or an exception, closes it at once instead of leaving the snapshot to the garbage collector.

### Declare parameter types { #declare-parameter-types }

Parameters are named and written `@name` in the SQL. Their types are inferred from the Python values, and Spanner infers the type of `None` and of an empty list from the statement. Declare a type in `param_types` when the inferred one is wrong. The common case is a vector: a list of Python floats is sent as `ARRAY<FLOAT64>`, which Spanner rejects where it expects `ARRAY<FLOAT32>`, so the script declares `param_types.Array(param_types.FLOAT32)`.

A numpy array of `float32` needs no declaration; it is sent as `ARRAY<FLOAT32>`. Install the `numpy` extra for it:

```python
import numpy

query = numpy.array([0.85, 0.15, 0.05], dtype=numpy.float32)
nearest = await db.execute(
    "SELECT title FROM albums ORDER BY COSINE_DISTANCE(embedding, @query) LIMIT 1",
    {"query": query},
)
```

A declared type also converts numbers of the other kind, which Spanner would reject: an `int` declared `FLOAT64` becomes a float, and a `float` declared `NUMERIC` is rounded to 9 decimal places. Pass a `Decimal` to get exact values. [Type mapping](../reference/types.md#value-conversion) has the rules.

### Read several queries at one timestamp { #read-several-queries-at-one-timestamp }

`snapshot()` opens a snapshot, a multi-use read-only transaction: every query in the block sees the data at the same timestamp, whatever is written in between, and takes no locks. Pass `ReadOptions` to read in the past:

```python
import datetime as dt

from aiospanner import ReadOptions

async with db.snapshot(ReadOptions(exact_staleness=dt.timedelta(seconds=15))) as snapshot:
    ...
```

A snapshot accepts `exact_staleness` and `read_timestamp`. `max_staleness` and `min_read_timestamp` work only for single reads, `execute` and `stream`; in a snapshot they raise `ProgrammingError`.

## Run a transaction you control { #run-a-transaction-you-control }

`run_in_transaction` from the tutorial retries the whole function when Spanner aborts it. When the work does not fit in a function, use `db.transaction()`. It commits when the block ends and rolls back when it raises, but it does not retry: an abort raises `TransactionAbortedError`, and running the work again is your job. Pass the `transaction_id` of the abort as `retry_of` to the next attempt, so Spanner raises the lock priority of the retry:

```python title="docs_src/advanced/data_api_transaction.py" hl_lines="28 31 50-51"
--8<-- "advanced/data_api_transaction.py"
```

It prints:

```text
['A1', 'A2']
2
```

The loop has no deadline and no wait between attempts; `run_in_transaction` has both. Keep the work inside the `async with` block free of effects outside the database, because it can run more than once.

Inside a read-write transaction:

| Method | Runs | Returns |
|---|---|---|
| `execute_sql(sql, params)` | A query, or DML with `THEN RETURN` | A `ResultSet`; for DML, `row_count` is set |
| `execute_update(sql, params)` | One DML statement | The number of rows changed |
| `batch_update(statements)` | Several DML statements, each a `Statement(sql, params, param_types)`, in one round trip | The row count of each statement |
| `buffer(mutations)` | Nothing yet: the mutations are applied at commit, after the DML | `None` |

Reads in the transaction see the DML that ran before them, but not buffered mutations. When a statement in `batch_update` fails, it raises, and the statements before it stay applied in the transaction. All of them take `param_types` like `execute`, and `execute_sql` and `execute_update` take a `request_tag` keyword.

```python
released = await txn.execute_sql(
    "UPDATE seats SET holder = NULL WHERE holder = @holder THEN RETURN seat", {"holder": "Ella"}
)
print(released.scalars(), released.row_count)
```

After a transaction ends, any call on it raises `InterfaceError`.

## Write rows with mutations { #write-rows-with-mutations }

A mutation writes rows at commit time without reading them first. It is the fastest way to load data, and the kind of mutation decides what happens to rows that already exist:

| Method | New row | Existing row |
|---|---|---|
| `insert` | Inserted | Fails with `IntegrityError` |
| `update` | Fails with `ProgrammingError` | Updates the given columns |
| `insert_or_update` | Inserted | Updates the given columns |
| `replace` | Inserted | Deleted and inserted again; columns you leave out become `NULL` |
| `delete` | Nothing | Deleted |

`insert`, `update`, `insert_or_update` and `replace` take a table, a list of columns and rows of values, and return a `WriteResult` with `rows`, `commits` and `commit_timestamps`. `delete` takes a table and a list of primary keys, each a tuple.

To apply several mutations, of any kinds and tables, in one atomic commit, build them with the `Mutation` class methods and pass them to `apply`:

```python
from aiospanner import Mutation

await db.apply(
    [
        Mutation.update("seats", ["concert", "seat", "holder"], [("jazz-night", "A3", "Nina")]),
        Mutation.insert("bookings", ["id", "holder", "seats"], [("b-1002", "Nina", 1)]),
        Mutation.delete("bookings", [("b-0999",)]),
    ]
)
```

`apply` does not split: the mutations must fit in one commit.

A commit that inserts rows begins its transaction first, at the cost of one more call, and is retried when Spanner aborts it for up to 120 seconds. A blind-write commit, which every other kind of mutation uses, carries a transaction Spanner does not protect from replays: when the client resends one whose answer was lost, its rows are written again, after anything that committed in between. An insert would then fail with `IntegrityError` although its rows were stored, which is why inserts avoid it. For the other kinds a replay is rare but not always harmless:

- An `update`, `insert_or_update` or `replace` can overwrite a change another transaction committed in between.
- An `update` replayed after a concurrent delete fails with `NOT_FOUND` although it applied.
- A `replace` deletes and inserts its rows again, and with `ON DELETE CASCADE` the child rows written in between go too.
- A commit timestamp column gets the timestamp of the replay.

When that matters, buffer the mutations in `run_in_transaction`, whose commit Spanner applies once.

### Declare column types { #declare-column-types }

A mutation sends each value as the client encodes its Python type, and Spanner does not convert it to the column type: an `int` for a `FLOAT64` column and a `float` for a `NUMERIC` column are rejected with `ProgrammingError`. Pass `column_types` with the type of those columns, and the values are converted as [query parameters are](../reference/types.md):

```python
from google.cloud.spanner_v1 import param_types

await db.insert(
    "products",
    ["id", "weight", "price"],
    [(1, 2, 9.99)],
    column_types={"weight": param_types.FLOAT64, "price": param_types.NUMERIC},
)
```

The `Mutation` class methods take the same keyword. Its keys must be spelled as in `columns`; a key that is not there raises `ValueError`, and so does a row that does not have one value per column.

### Large writes are split into several commits { #large-writes-are-split-into-several-commits }

Spanner accepts at most 80,000 mutations and 100 MiB per commit, and each column value counts as one mutation; see [Quotas and limits](https://cloud.google.com/spanner/quotas#limits-for-creating-reading-updating-and-deleting-data). `insert`, `update`, `insert_or_update`, `replace` and `delete` split a large write into consecutive commits that stay under those limits:

- **Each commit is atomic; the write as a whole is not.** To require a single commit, pass `atomic=True`: the call raises `ValueError` instead of splitting. `delete` has no such option.
- **Declare your indexes.** Every secondary index entry a row touches also counts as a mutation, and the split cannot see your schema. Pass `limits=BatchLimits(index_mutations_per_row=...)` with the number of indexes the write updates.
- **Send commits in parallel** with `concurrency`, such as `concurrency=4`. The default is one commit at a time.

`BatchLimits` fields:

| Field | Default | Meaning |
|---|---|---|
| `max_mutations` | 64,000, 80% of the limit | Mutations per commit; at most 80,000 |
| `max_bytes` | 80 MiB, 80% of the limit | Estimated payload per commit |
| `max_rows` | 20,000 | Rows per commit, whatever the other limits allow |
| `index_mutations_per_row` | 0 | Secondary index entries written per row |

A single row that exceeds the limits by itself raises `ValueError` before anything is written.

`max_bytes` counts the values you write, as the client encodes them. Spanner also counts the secondary index entries a commit writes toward its 100 MiB, and the split cannot see them: lower `max_bytes` for a table whose indexes store large columns.

### Find out what a failed write applied { #find-out-what-a-failed-write-applied }

When a commit fails, no further commit starts, and the commits already sent finish. If the write was split, the error's `partial_result` is the `WriteResult` of the commits that were applied, and the error has a note with the same counts:

```python title="docs_src/advanced/data_api_bulk.py" hl_lines="31-36"
--8<-- "advanced/data_api_bulk.py"
```

It prints:

```text
5000 3
2 rows were written in 2 commits
2
100
[0, 1]
```

`partial_result` is `None` when the write needed one commit, because then nothing was written. With `concurrency` above 1, the commits that were applied are not necessarily the first ones, so resume from the count only when `concurrency` is 1. To resume a failed load without tracking which rows went in, write with `insert_or_update` and run the whole load again.

If the calling task is cancelled during a split write, the commits in flight are cancelled too, their outcome is unknown, and nothing reports what was applied.

### Delete rows { #delete-rows }

`delete(table, keys)` deletes rows by primary key and splits like the other writes; each key is a tuple, even for a single-column key. `delete_all(table)` deletes every row of a table in one commit. On a large table, prefer partitioned DML, which is not bound by the mutation limit, as the script does with `DELETE FROM tracks WHERE TRUE`.

## Load unrelated rows with BatchWrite { #load-unrelated-rows-with-batchwrite }

`batch_write` sends groups of mutations that Spanner commits independently and in any order. It suits high-volume loads of rows that do not depend on each other. Each group is atomic, but some groups can fail while others commit.

!!! warning "Groups can be applied more than once"
    `BatchWrite` has no replay protection: Spanner may apply a group twice. Use `insert_or_update` or `replace`, never `insert`, which fails on the second application. See [the limitations of batch write](https://cloud.google.com/spanner/docs/batch-write#limitations).

`batch_write` returns a list of `BatchWriteResult`, one per response from Spanner. Each covers the groups at the positions in `indexes`, with `ok`, an error `message` and a `commit_timestamp`. By default the call raises `DatabaseError` naming the failed groups; pass `raise_on_error=False` to inspect every result yourself.

If the stream of responses breaks halfway, the raised error carries `partial_batch_results`: the `BatchWriteResult` of every response received before the failure. Groups they list as `ok` were committed; a group in none of them has an unknown outcome. It is `None` when no response had arrived.

## Update or delete a whole table { #update-or-delete-a-whole-table }

Partitioned DML runs an `UPDATE` or `DELETE` over a table of any size without hitting the mutation limit, as the script does:

```python
updated = await db.execute_partitioned_dml(
    "UPDATE tracks SET plays = 1 WHERE id <= @last", {"last": 100}
)
```

`INSERT` is not allowed. The statement is not atomic across the table and Spanner can apply it to a row more than once, so write it to give the same result when repeated; [Isolation, autocommit and partitioned DML](isolation.md#update-or-delete-a-whole-table) lists the rules.

## Change the schema { #change-the-schema }

```python
await db.update_ddl(
    [
        "CREATE TABLE albums (id INT64 NOT NULL, title STRING(MAX)) PRIMARY KEY (id)",
        "CREATE INDEX albums_by_title ON albums (title)",
    ]
)
```

The call waits until Spanner finishes. Send related statements together: one call is one schema change, and Spanner validates and applies the statements in order. If a statement fails, the ones before it can stay applied.

## Related { #related }

- [Bulk writes with the data API](../tutorial/data-api.md)
- [Database reference](../reference/database.md)
- [Request priority and tags](request-options.md)
- [Migrate from the google-cloud-spanner client](../how-to/migrate-google-cloud-spanner.md)
