---
description: "Set Cloud Spanner request priority and tags from SQLAlchemy and the data API, limit how long a call takes and find the tags in Spanner statistics."
---

# Request priority and tags

Spanner lets each request carry a priority, and lets you label requests and transactions with tags that show up in its built-in statistics. This page shows how to set both from SQLAlchemy and from the data API, and where to find the tags afterwards.

- **Priority** (`"low"`, `"medium"` or `"high"`) tells Spanner which work to serve first when the instance is busy. Give batch jobs `"low"` so they yield to user requests.
- **Request tags** label single statements. They appear in query statistics.
- **Transaction tags** label read-write transactions. They appear in transaction and lock statistics.

A tag is at most 50 characters of printable ASCII; Spanner truncates longer tags. A `key=value` form such as `app=checkout` makes them simpler to filter.

## Tag and prioritize SQLAlchemy work { #tag-and-prioritize-sqlalchemy-work }

| Option | Where | Applies to |
|---|---|---|
| `request_priority` | Connection or engine execution option | Every query, DML statement and commit of the connection |
| `transaction_tag` | Connection or engine execution option | The read-write transactions of the connection, including each `AUTOCOMMIT` DML statement |
| `request_tag` | Statement execution option | One query or DML statement |

```python
from sqlalchemy import func, select

batch = engine.execution_options(request_priority="low", transaction_tag="app=nightly-report")

async with batch.connect() as conn:
    count = select(func.count()).select_from(Singer)
    await conn.execute(count.execution_options(request_tag="report=totals"))
```

`batch` shares the pool of `engine`. Like every connection option, the priority and the transaction tag are reset when the connection returns to the pool.

For an ORM session, bind a session factory to the derived engine, or set the statement option on the ORM statement:

```python
from sqlalchemy.ext.asyncio import async_sessionmaker

low_priority_sessions = async_sessionmaker(batch, expire_on_commit=False)

async with low_priority_sessions() as session:
    await session.scalars(select(Singer).execution_options(request_tag="report=singers"))
```

Partitioned DML and DDL carry neither a priority nor a tag.

## Tag and prioritize data API calls { #tag-and-prioritize-data-api-calls }

Reads take `ReadOptions`; writes and transactions take `TransactionOptions`.

```python
import datetime as dt

from aiospanner import ReadOptions, TransactionOptions

rows = await db.execute(
    "SELECT name FROM singers", options=ReadOptions(request_tag="report=names", priority="low")
)

await db.insert_or_update(
    "singers",
    ["id", "name"],
    [(uuid.uuid4(), "Nina Simone")],
    options=TransactionOptions(transaction_tag="job=import", priority="low"),
)
```

`ReadOptions` fields, for `execute`, `stream` and `snapshot`:

| Field | Effect |
|---|---|
| `request_tag` | Tag of the read. In a snapshot, `execute_sql(..., request_tag=...)` overrides it for one query. |
| `priority` | Priority of the read |
| `exact_staleness`, `read_timestamp`, `max_staleness`, `min_read_timestamp` | Staleness; at most one, and the last two only for single reads (`execute` and `stream`) |

`TransactionOptions` fields, for `run_in_transaction`, `transaction`, `apply`, `insert`, `update`, `insert_or_update`, `replace`, `delete`, `delete_all` and `batch_write`:

| Field | Effect |
|---|---|
| `transaction_tag` | Tag of the transaction or commit |
| `priority` | Priority of the statements and the commit |
| `max_commit_delay` | A `timedelta` from 0 to 500 ms that Spanner may wait before committing, to batch commits and raise throughput at the cost of latency |
| `exclude_txn_from_change_streams` | Leave the writes out of change streams that allow it |
| `isolation_level` | `"serializable"` or `"repeatable_read"`; see [Isolation](isolation.md) |

`batch_write` uses only `priority` and `exclude_txn_from_change_streams`, and ignores the other fields.

Inside a transaction, `execute_sql` and `execute_update` take a `request_tag` keyword for each statement:

```python
async def rename(txn: ReadWriteTransaction) -> int:
    return await txn.execute_update(
        "UPDATE singers SET name = @name WHERE id = @id",
        {"name": "Nina Simone", "id": singer_id},
        request_tag="action=rename",
    )


await db.run_in_transaction(rename, options=TransactionOptions(transaction_tag="app=admin"))
```

## Limit how long a data API call takes { #limit-how-long-a-data-api-call-takes }

`ReadOptions(timeout=...)` and `TransactionOptions(timeout=...)` set, in seconds, the deadline of each request a query or statement sends to Spanner. A request that misses it fails with `OperationalError`. Without them the client's defaults apply: an hour for a streamed query and 30 seconds for a DML statement.

```python
from aiospanner import ReadOptions, TransactionOptions

rows = await db.execute("SELECT id FROM bookings", options=ReadOptions(timeout=5))
await db.run_in_transaction(book, options=TransactionOptions(timeout=10))
await db.update_ddl(["CREATE INDEX bookings_by_holder ON bookings (holder)"], timeout=600)
```

- The timeout bounds one attempt, not the whole call. The client retries transient errors such as `UNAVAILABLE` with a fresh deadline, so a call can take longer than its timeout when Spanner is unavailable.
- A streamed query's deadline also runs while your code processes rows, so a slow consumer can fail after some rows arrived.
- A transaction timeout covers each statement of the transaction. Commits and rollbacks keep the client's own deadlines, and `run_in_transaction(timeout=...)`, a different setting, bounds the retries of the whole unit.
- A DML statement that timed out may still have run on Spanner: roll the transaction back rather than commit it.
- Mutation writes (`insert`, `update`, `write`, `delete_all` and the like) and `batch_write` do not use the timeout.
- `update_ddl(timeout=...)` bounds the wait for the schema change and raises `OperationalError` when it expires. The change keeps running on Spanner and may still finish.
- On the threaded backend a timeout also frees the worker thread after one attempt, which a cancelled task does not.

The DB-API passes on the timeout of the `ReadOptions` given as its `staleness`, so it applies to read-only queries. It sets no timeout on read-write statements, and neither does the SQLAlchemy dialect.

## Find tags in Spanner statistics { #find-tags-in-spanner-statistics }

Spanner aggregates statistics in `SPANNER_SYS` tables, which you query like any other table from the Google Cloud console or a client:

| Statistics | Where the tag is |
|---|---|
| Query statistics (`SPANNER_SYS.QUERY_STATS_TOP_*`) | The `REQUEST_TAG` column |
| Transaction statistics (`SPANNER_SYS.TXN_STATS_TOP_*`) | The `TRANSACTION_TAG` column |
| Lock statistics (`SPANNER_SYS.LOCK_STATS_TOP_*`) | The `transaction_tag` field of each entry in `SAMPLE_LOCK_REQUESTS` |

Read-only transactions have no transaction tag; tag their statements with request tags. See [Troubleshoot with request tags and transaction tags](https://cloud.google.com/spanner/docs/introspection/troubleshooting-with-tags). The emulator accepts tags and priorities but has no `SPANNER_SYS` statistics.

## Related { #related }

- [Engine and pool options](engine-options.md)
- [Data API in depth](data-api.md)
- [Options and results reference](../reference/options.md)
- [Configuration and execution options](../reference/configuration.md)
