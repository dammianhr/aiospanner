---
description: "Run read-only, stale and single reads on Cloud Spanner with aiospanner: read without locks and read the table as it was before a write."
---

# Read-only and stale reads

This page reads singers without taking locks, reads the table as it was before a write, and runs single reads that accept slightly old data:

```python title="docs_src/tutorial/reads.py" hl_lines="28-30 46-49 58-60 63-67"
--8<-- "tutorial/reads.py"
```

It needs the emulator and `DATABASE_URL` from [First steps](first-steps.md).

## Run it { #run-it }

```bash
python docs_src/tutorial/reads.py
```

```text
3 singers: ['Ella Fitzgerald', 'Miriam Makeba', 'Nina Simone']
Singers before Billie: 3
Singers now: 4
```

## Choose the kind of connection { #choose-the-kind-of-connection }

A plain `engine.connect()` or session opens a read-write transaction, and its reads take shared locks until it ends, as [Transactions and retries](transactions.md) explains. Spanner recommends read-only transactions for work that only reads: they take no locks, Spanner never aborts them, and they can run on any replica. See [Transactions](https://cloud.google.com/spanner/docs/transactions) in the Spanner documentation.

| You want to | Use | What Spanner does |
|---|---|---|
| Read and write in one unit of work | The default connection | A read-write transaction. Reads take shared locks until commit or rollback. |
| Only read | `read_only=True` | A read-only snapshot. No locks, and every read sees the same timestamp. |
| Run independent statements | `isolation_level="AUTOCOMMIT"` | Each query is a single read without locks; each DML statement is its own transaction. |

All three are execution options on the engine. `engine.execution_options(...)` returns a copy of the engine that shares its pool and its Spanner client, so derive each kind once and reuse it:

```python title="docs_src/tutorial/reads.py"
--8<-- "tutorial/reads.py:26:30"
```

## Read without locks { #read-without-locks }

Bind a session factory to the read-only engine and use it wherever you only read:

```python title="docs_src/tutorial/reads.py"
--8<-- "tutorial/reads.py:46:49"
```

Both queries run in one read-only snapshot, so the count and the names agree even if another transaction writes between them.

DML on a read-only connection fails with `ProgrammingError: a read-only transaction cannot run DML`, and DDL with `ProgrammingError: a read-only connection cannot run DDL`. Keep writes and schema changes on the default engine and its sessions.

!!! note "Not an access control"
    `read_only=True` catches mistakes in your code, but the same credentials can still write through another connection. To stop an app from writing, grant its service account or [database role](../advanced/cloud.md) read permissions only.

## Read data as it was { #read-data-as-it-was }

Pass `staleness` to read at an earlier time. The script records the time on Spanner's clock, adds a singer, and then reads at the recorded time:

```python title="docs_src/tutorial/reads.py"
--8<-- "tutorial/reads.py:52:60"
```

The stale read counts 3 singers: Billie Holiday was added after `before`. `staleness` takes a dict with one of these keys, or an `aiospanner.ReadOptions`:

| Key | Reads at | Works with |
|---|---|---|
| `read_timestamp` | Exactly this `datetime` | `read_only=True` and `isolation_level="AUTOCOMMIT"` |
| `exact_staleness` | Exactly this `timedelta` ago | `read_only=True` and `isolation_level="AUTOCOMMIT"` |
| `max_staleness` | A time Spanner picks, at most this `timedelta` ago | `isolation_level="AUTOCOMMIT"` only |
| `min_read_timestamp` | A time Spanner picks, no earlier than this `datetime` | `isolation_level="AUTOCOMMIT"` only |

For example, `staleness={"exact_staleness": dt.timedelta(seconds=10)}` reads the data as it was 10 seconds ago. Spanner can serve stale reads from the nearest replica without waiting for the latest writes, which makes them faster on a multi-region instance. See [Timestamp bounds](https://cloud.google.com/spanner/docs/timestamp-bounds).

A stale read sees the schema of its time too. Reading at a time before a table existed fails with `ProgrammingError` ... `400 Table not found: singers`. On a fresh emulator database, wait until the table is older than the staleness you ask for.

## Run single reads { #run-single-reads }

With `isolation_level="AUTOCOMMIT"`, each query runs alone, as a single read without locks. This is the only mode that accepts `max_staleness` and `min_read_timestamp`, because Spanner allows them only for single reads:

```python title="docs_src/tutorial/reads.py"
--8<-- "tutorial/reads.py:62:67"
```

Spanner may return data up to 10 seconds old. The emulator returns the latest data, so the script counts 4 singers. With `read_only=True`, these two keys fail with `ProgrammingError: max_staleness and min_read_timestamp are only valid for single-use reads`.

On an autocommit connection each DML statement commits on its own, and aiospanner runs it again if Spanner aborts it. A large `UPDATE` or `DELETE` can run as partitioned DML instead; see [Isolation, autocommit and partitioned DML](../advanced/isolation.md).

## Recap { #recap }

- Use `engine.execution_options(read_only=True)` for work that only reads: no locks, no aborts, one snapshot.
- `staleness` reads at an earlier time: `read_timestamp` or `exact_staleness` on read-only connections, all four keys on autocommit connections.
- `isolation_level="AUTOCOMMIT"` runs each query as a single read and each DML statement as its own transaction.
- Derive each engine once; the copies share the pool and the Spanner client.

Next: [Vector search](vector-search.md).
