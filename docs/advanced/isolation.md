---
description: "Choose a serializable, repeatable-read or AUTOCOMMIT isolation level for aiospanner connections, and update or delete a whole table with partitioned DML."
---

# Isolation, autocommit and partitioned DML

The `isolation_level` execution option decides how a connection runs its statements: in a serializable read-write transaction (the default), in a repeatable-read one, or in `AUTOCOMMIT` mode, where every statement stands alone. This page explains each mode and how to update or delete a whole table with partitioned DML.

## Pick an isolation level { #pick-an-isolation-level }

| Level | What Spanner does | Use it for |
|---|---|---|
| `"SERIALIZABLE"` (default) | Transactions behave as if they ran one after another. Under contention Spanner aborts one of two conflicting transactions. | Most work. |
| `"REPEATABLE READ"` | Snapshot isolation: every read sees the data as of the start of the transaction, and a commit fails only when another transaction wrote the same data. | Read-heavy transactions with frequent aborts, and code ported from databases that default to this level. |
| `"AUTOCOMMIT"` | No transaction spans statements; see [Run statements without a transaction](#run-statements-without-a-transaction). | Independent statements, DDL, partitioned DML. |

```python
repeatable = engine.execution_options(isolation_level="REPEATABLE READ")

async with repeatable.begin() as conn:
    ...
```

`"REPEATABLE_READ"`, with an underscore, works too: SQLAlchemy accepts either spelling.

!!! warning "Write skew"
    Repeatable read allows write skew: two transactions each read a condition, write different rows, and together break a rule that each one checked. Spanner's example is two doctors going off call at once, leaving nobody on call. Where a decision depends on rows you do not write, read them with `SELECT ... FOR UPDATE` (`.with_for_update()`), or stay on `SERIALIZABLE`. See [Isolation levels](https://cloud.google.com/spanner/docs/isolation-levels) in the Spanner documentation.

An abort can still happen under repeatable read, so keep units of work in `run_transaction`.

The isolation level applies to read-write transactions. Read-only connections (`read_only=True`) and `AUTOCOMMIT` reads take no locks and are not affected. A read-only connection rejects DML and DDL to catch mistakes; it is not [access control](../security.md#access-control).

In the data API, set the level in `TransactionOptions`:

```python
from aiospanner import TransactionOptions

await db.run_in_transaction(
    move_seats, options=TransactionOptions(isolation_level="repeatable_read")
)
```

`TransactionOptions(isolation_level=...)` takes `"serializable"` or `"repeatable_read"`, lowercase with an underscore. `None`, the default, leaves the choice to Spanner, which uses serializable.

## Run statements without a transaction { #run-statements-without-a-transaction }

```python
auto = engine.execution_options(isolation_level="AUTOCOMMIT")

async with auto.connect() as conn:
    await conn.execute(insert(Singer).values(id=uuid.uuid4(), name="Grace"))
```

With `AUTOCOMMIT`, each kind of statement runs on its own:

| Statement | How it runs |
|---|---|
| Query | A single read: no locks. It can use every `staleness` option, including `max_staleness` and `min_read_timestamp`. |
| DML, with or without `RETURNING` | Its own read-write transaction, committed at once and retried when Spanner aborts it, for up to 120 seconds. |
| `executemany` of one DML statement | One read-write transaction that sends the rows as batch DML, 500 statements per round trip, retried as a whole. |
| DDL | Applied at once, one schema change per statement. |

Because each DML statement commits by itself, a later statement that fails does not undo the earlier ones.

DDL one statement at a time is slow: each schema change is a long-running operation. To create many tables or indexes, run the DDL in a regular transaction, where the dialect collects it and applies it in one operation at commit:

```python
async with engine.begin() as conn:
    await conn.run_sync(Base.metadata.create_all)
```

## Update or delete a whole table { #update-or-delete-a-whole-table }

A commit can hold at most 80,000 mutations, so an `UPDATE` or `DELETE` over a large table can fail in a regular transaction. Partitioned DML has no such limit: Spanner applies the statement partition by partition. Turn it on for `AUTOCOMMIT` connections with `autocommit_dml_mode`:

```python
bulk = engine.execution_options(
    isolation_level="AUTOCOMMIT", autocommit_dml_mode="partitioned_non_atomic"
)

async with bulk.connect() as conn:
    result = await conn.execute(update(Singer).values(name=func.upper(Singer.name)))
    print(result.rowcount)  # at least this many rows changed
```

!!! warning "Partitioned DML is not atomic"
    Spanner can apply the statement to some partitions and fail on others, and it can apply it to a row more than once. Write statements that give the same result when repeated: `SET name = UPPER(name)` is safe, `SET plays = plays + 1` is not. See [Partitioned DML](https://cloud.google.com/spanner/docs/dml-partitioned).

Rules:

- Only `UPDATE` and `DELETE` statements are allowed; Spanner rejects `INSERT`.
- `rowcount` is a lower bound of the rows changed.
- The mode applies to single statements without `RETURNING`. A statement with `RETURNING`, and `executemany`, still run as regular transactions.
- An `UPDATE` or `DELETE` without a `WHERE` clause gets `WHERE TRUE`, which GoogleSQL requires.

The data API runs the same operation with [`execute_partitioned_dml`](data-api.md#update-or-delete-a-whole-table).

## Related { #related }

- [Transactions and retries](../tutorial/transactions.md)
- [Read-only and stale reads](../tutorial/reads.md)
- [Engine and pool options](engine-options.md)
- [Spanner for SQLAlchemy users](../learn/spanner.md)
