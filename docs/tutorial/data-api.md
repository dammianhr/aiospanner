---
description: "Load 30,000 rows with Cloud Spanner mutations, then change, count and delete them with partitioned DML from async Python."
---

# Bulk writes with the data API

This page loads 30,000 song plays with mutations, changes and counts them, and deletes the old ones with <dfn title="a DELETE or UPDATE that Spanner splits into partitions and applies one by one, outside a single atomic transaction">partitioned DML</dfn>, all through `aiospanner.Database` and without SQLAlchemy:

```python title="docs_src/tutorial/data_api.py" hl_lines="24-25 49-51 54 61 66-68"
--8<-- "tutorial/data_api.py"
```

`Database` is aiospanner's data API: Spanner without an ORM, for the bulk work that SQL is a poor fit for. You can use it alone or next to a SQLAlchemy engine. The script needs the emulator and `DATABASE_URL` from [First steps](first-steps.md).

## Run it { #run-it }

```bash
python docs_src/tutorial/data_api.py
```

```text
atomic=True: 30000 rows need 2 commits; atomic=True allows only one
Inserted 30000 rows in 2 commits
Renamed plays: 6000
Plays: 30000
  Feeling Good: 6000
  Pata Pata: 6000
  Sinner Man: 6000
  Strange Fruit: 6000
  Summertime: 6000
Deleted at least 10080 plays older than a week
```

## Open a database { #open-a-database }

```python title="docs_src/tutorial/data_api.py"
--8<-- "tutorial/data_api.py:23:25"
```

`Database.from_path` takes the database path, `projects/<project>/instances/<instance>/databases/<database>`, and an optional `backend`. The script takes both from `DATABASE_URL`, so it uses the same database as the other chapters; in your code, pass the path directly:

```python
db = Database.from_path("projects/my-project/instances/my-instance/databases/my-database")
```

`async with db:` opens the client and closes it when the block ends. For a long-lived object, call `await db.open()` at startup and `await db.close()` at shutdown. [Data API in depth](../advanced/data-api.md) lists the other options, such as `credentials`.

The script creates its table with `db.update_ddl`, which applies a list of DDL statements as one schema change and waits for it. `IF NOT EXISTS` lets the script run again.

## Query { #query }

```python title="docs_src/tutorial/data_api.py"
--8<-- "tutorial/data_api.py:57:63"
```

`execute` runs a query as a single read without locks and reads the whole result into memory. Parameters are named and written `@name` in the SQL, with their values in a dict:

```python
rows = await db.execute("SELECT song FROM plays WHERE song = @song LIMIT 3", {"song": "Pata Pata"})
```

The result has `rows.scalar()` for the first value, `rows.scalars()` for the first column of every row, `rows.mappings()` for dicts and `rows.keys` for the column names.

`stream` returns the rows one at a time without holding the whole result in memory. Wrap it in `contextlib.aclosing()`, as the script does, so the stream closes even if you stop early.

## Change data in a transaction { #change-data-in-a-transaction }

`run_in_transaction` runs your function in a read-write transaction, commits it and runs it again when Spanner aborts the transaction:

```python title="docs_src/tutorial/data_api.py"
--8<-- "tutorial/data_api.py:15:19"
```

```python title="docs_src/tutorial/data_api.py"
--8<-- "tutorial/data_api.py:54:55"
```

The rules are the ones for `run_transaction` in [Transactions and retries](transactions.md#rules-for-the-unit-of-work): the function can run more than once, so it must not have effects outside the database, and it must not commit. Retries stop after `timeout` seconds, 120 by default. `execute_update` returns the number of rows a DML statement changed.

## Write rows with mutations { #write-rows-with-mutations }

A mutation writes rows at commit time without reading first. It is the fastest way to load data:

```python title="docs_src/tutorial/data_api.py"
--8<-- "tutorial/data_api.py:38:52"
```

Each write method takes a table, the column names and the rows as tuples in column order, and returns a `WriteResult` with `rows` and `commits`:

| Method | Does |
|---|---|
| `insert` | Inserts rows; fails if a row exists |
| `update` | Updates rows; fails if a row does not exist |
| `insert_or_update` | Inserts new rows and updates existing ones |
| `replace` | Deletes and inserts each row, so columns you leave out become `NULL` |
| `delete` | Deletes rows by primary key; takes keys instead of columns and rows |

### Large writes are split into several commits { #large-writes-are-split-into-several-commits }

Spanner accepts at most 80,000 mutations and 100 MiB per commit, and each column value counts as one mutation; see [Quotas and limits](https://cloud.google.com/spanner/quotas#limits-for-creating-reading-updating-and-deleting-data). aiospanner splits a large write into commits that stay under those limits. The 30,000 plays above took 2 commits.

- **Declare your indexes.** Every secondary index entry a row touches also counts as a mutation, and the split cannot see your schema. `plays` has one index, `plays_by_song`, so the script passes `BatchLimits(index_mutations_per_row=1)`. Without it, a table with several indexes can exceed the limit and the commit fails.
- **The write as a whole is not atomic.** Each commit is. If a later commit fails, the earlier ones stay written. To require a single commit, pass `atomic=True` to `insert`, `update`, `insert_or_update` or `replace`: the call raises `ValueError` instead of splitting, as the first line of the output shows. `delete` has no such option.

To resume a failed load without tracking which rows went in, write with `insert_or_update` and run the whole load again. [Data API in depth](../advanced/data-api.md) shows how to read what a failed write committed, and how to send commits concurrently.

## Delete old rows with partitioned DML { #delete-old-rows-with-partitioned-dml }

Partitioned DML runs an `UPDATE` or `DELETE` over a table of any size without hitting the mutation limit:

```python title="docs_src/tutorial/data_api.py"
--8<-- "tutorial/data_api.py:65:69"
```

Spanner applies the statement partition by partition. It is not atomic across the table, and Spanner can apply the statement to a row more than once, so write statements that give the same result when repeated: `DELETE ... WHERE played_at < @cutoff` does, `UPDATE ... SET count = count + 1` does not. The returned count is a lower bound. `INSERT` is not allowed. See [Partitioned DML](https://cloud.google.com/spanner/docs/dml-partitioned).

The script clears the table the same way when it starts, with `DELETE FROM plays WHERE TRUE`.

!!! warning
    Partitioned DML cannot be rolled back. Check the `WHERE` clause before you run it against a real database.

## When it fails { #when-it-fails }

Errors from the database are subclasses of `aiospanner.Error`. The common ones:

| Exception | Raised for |
|---|---|
| `IntegrityError` | `insert` of a row that exists, a duplicate unique index entry, a `NOT NULL` violation |
| `ProgrammingError` | Invalid SQL, an unknown table or column, `update` of a row that does not exist |
| `TransactionAbortedError` | Spanner aborted a transaction outside `run_in_transaction`; run the whole unit of work again |
| `ValueError` | `atomic=True` for rows that need several commits; not an `aiospanner.Error` |

[Errors](../advanced/errors.md) lists every exception and what to do about it.

## Recap { #recap }

- `Database.from_path(path)` opens the data API; use it as `async with db:`.
- `execute` and `stream` run queries as single reads; `run_in_transaction` retries read-write work.
- `insert`, `update`, `insert_or_update`, `replace` and `delete` write with mutations, split into commits that fit Spanner's limits.
- Declare secondary indexes with `BatchLimits(index_mutations_per_row=...)`, and pass `atomic=True` when the write must be one commit.
- `execute_partitioned_dml` updates or deletes any number of rows, not atomically.

Next: [Use it in a web app](web-app.md).
