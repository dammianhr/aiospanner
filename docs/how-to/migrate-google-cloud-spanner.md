---
title: "Migrate from the google-cloud-spanner client to async"
description: "Move code that calls the synchronous google-cloud-spanner client to the async data API of aiospanner."
---

# Migrate from the google-cloud-spanner client

This recipe moves code that calls the synchronous [google-cloud-spanner](https://cloud.google.com/python/docs/reference/spanner/latest) client (`Client`, `Instance`, `Database`) to aiospanner's [data API](../advanced/data-api.md), `aiospanner.Database`. The two are close: both run SQL, apply mutations, retry aborted transactions and run partitioned DML. What changes is that every call is a coroutine, and that a few calls have no counterpart.

Before you start:

- The code that uses the database has to run in an event loop. If your application is synchronous and will stay so, keep the client.
- Check the [calls that have no counterpart](#calls-with-no-counterpart) against what your code uses before you start.
- If you use the client through SQLAlchemy, you want [Migrate from sqlalchemy-spanner](migrate-sqlalchemy-spanner.md) instead.

## Open the database { #open-the-database }

`Database.from_path` takes the resource name, so there is no `Client`, `Instance` or session pool to create. It builds the client for you; pass `credentials` and `client_options` to it, as the [engine options](../advanced/engine-options.md#pass-credentials-and-client-options) do.

Before:

```python
from google.cloud import spanner

client = spanner.Client(project="my-project")
database = client.instance("my-instance").database("my-database")
```

After:

```python
from aiospanner import Database

async with Database.from_path(
    "projects/my-project/instances/my-instance/databases/my-database"
) as db:
    ...
```

The `async with` block opens the database and closes it, with the client it created. Outside a block, call `await db.open()` and `await db.close()`. Create it inside the running event loop; see [Use aiospanner in other async applications](async-workloads.md).

## Replace each call { #replace-each-call }

| Task | google-cloud-spanner | aiospanner |
|---|---|---|
| Run one query | `with database.snapshot() as snapshot: snapshot.execute_sql(sql, params=..., param_types=...)` | `await db.execute(sql, params, param_types=...)`; the whole result is fetched |
| Stream a large result | Iterate the result of `execute_sql` | `async for row in db.stream(sql, params)`; wrap it in `contextlib.aclosing()` to stop early |
| Several reads at one timestamp | `database.snapshot(multi_use=True)` | `async with db.snapshot() as snapshot:` then `await snapshot.execute_sql(...)` |
| Stale reads | `snapshot(exact_staleness=...)`, `max_staleness`, `read_timestamp`, `min_read_timestamp` | `ReadOptions(...)` with the same four fields, passed as `options=`; `max_staleness` and `min_read_timestamp` work for `execute` and `stream` only |
| Read-write transaction, retried on abort | `database.run_in_transaction(fn, *args)` | `await db.run_in_transaction(fn, options=..., timeout=...)`; `fn` is a coroutine function that receives only the transaction, so bind arguments with a closure or `functools.partial` |
| Transaction you control | Create a session and a transaction yourself | `async with db.transaction() as txn:`; an abort is raised, not retried |
| DML in a transaction | `transaction.execute_update(sql, params, param_types)` and `transaction.batch_update(...)` | `await txn.execute_update(...)` and `await txn.batch_update([Statement(...)])` |
| Mutations in a transaction | `transaction.insert(...)` and the other mutation methods | `txn.buffer([Mutation.insert(...)])`, applied at commit |
| Mutations outside a transaction | `with database.batch() as batch: batch.insert(...)` | `await db.insert(table, columns, rows)`, `update`, `insert_or_update` and `replace`; a write too large for one commit is split |
| One atomic commit of mutations | One `batch` block | `await db.apply([Mutation...])`; the mutations must fit in one commit |
| Delete rows | `batch.delete(table, KeySet(...))` | `await db.delete(table, keys)` with a list of primary keys, or `await db.delete_all(table)` |
| Partitioned DML | `database.execute_partitioned_dml(sql, params, param_types)` | `await db.execute_partitioned_dml(sql, params, param_types=...)` |
| Schema changes | `database.update_ddl(statements).result()` | `await db.update_ddl(statements)`, which waits for the operation |
| Request tags and priority | `request_options=RequestOptions(...)`; for a transaction tag, `run_in_transaction(..., transaction_tag=...)` | `ReadOptions(request_tag=..., priority=...)` and `TransactionOptions(transaction_tag=..., priority=...)` |

`param_types` are the same objects in both: import them from `google.cloud.spanner_v1`. Parameters are named, `@name`; on a PostgreSQL-dialect database they are `$1`, `$2`..., with the values under `p1`, `p2`...

A result is a `ResultSet`: iterate it for tuples, or call `mappings()` for dicts, `scalars()` for the first column and `scalar()` for one value. [Read query results](../advanced/data-api.md#read-query-results) in the data API guide shows each form.

Transactions work the same way, with one rule that matters more here: the function you pass to `run_in_transaction` can run more than once, so it must not have side effects outside the transaction. See [Errors](../advanced/errors.md#operationalerror-wrapping-transactionabortederror) for what an abort raises and [ADR-0002](../decisions/0002-retry-priority.md) for how a retry gets a higher lock priority.

## Change your error handling { #change-your-error-handling }

The client raises `google.api_core.exceptions` such as `Aborted`, `NotFound` and `AlreadyExists`. aiospanner raises its own exceptions, which follow PEP 249. Replace each `except` with the class in the [error table](../advanced/errors.md), and catch `TransactionAbortedError` where you caught `Aborted` outside `run_in_transaction`.

## Calls with no counterpart { #calls-with-no-counterpart }

These client features have no equivalent in `aiospanner.Database`, so keep the client for them, or use SQL:

- **Reads by key** (`snapshot.read`, `KeySet`, `KeyRange`, and reads through an index). Run a `SELECT` with a `WHERE` on the key. A read-only transaction has `execute_sql` only.
- **Partitioned queries** (`batch_snapshot`). Run your own queries over key ranges, or use `execute_partitioned_dml` for an `UPDATE` or `DELETE`.
- **Administration** of instances, databases, backups and operations. `update_ddl` changes the schema of an existing database. For the emulator, `aiospanner.testing` has helpers that create and drop databases; see [Test with the emulator](../tutorial/testing.md).
- **Sessions and pools.** You do not create sessions: the client manages them, and a pooled SQLAlchemy engine sets its own pool size; see [Size the connection pool](../advanced/engine-options.md#size-the-connection-pool).

## Check the result { #check-the-result }

1. Run the code against the [emulator](../tutorial/testing.md) first. Where a call behaves differently from Cloud Spanner, [the emulator differences](../advanced/limitations.md#where-the-emulator-differs-from-cloud-spanner) list it.
2. Search your code for `.result()`, `with database.snapshot()` and `run_in_transaction(`: each is a place where a missing `await` shows up as `RuntimeWarning: coroutine ... was never awaited`.

## Related { #related }

- [Data API in depth](../advanced/data-api.md)
- [Database reference](../reference/database.md)
- [Alternatives and comparisons](../about/alternatives.md)
- [Errors](../advanced/errors.md)
