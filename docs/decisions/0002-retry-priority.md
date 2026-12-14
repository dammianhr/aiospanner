---
description: "ADR-0002: why aiospanner retries name the transaction they replace, so Spanner can raise the lock priority of a retried aborted transaction."
---

# ADR-0002: Retries name the transaction they replace

## Status

Accepted

## Date

2026-11-10

## Context

Spanner aborts read-write transactions to resolve lock conflicts and expects the client to run them again. To keep a contended transaction from being aborted forever, Spanner raises the lock priority of a retry: "Each retry that results in an `ABORTED` error increases the transaction's lock priority" ([Transactions](https://cloud.google.com/spanner/docs/transactions)).

Spanner needs to know that a transaction is a retry. With regular sessions it knows when the retry runs in the same session. `google-cloud-spanner` 3.71 uses multiplexed sessions for read-write transactions by default, and one multiplexed session carries every transaction of the client, so the session identifies nothing. The retry has to name the transaction it replaces, in `TransactionOptions.ReadWrite.multiplexed_session_previous_transaction_id`.

The client sets that field only inside its own retry loop, `Session.run_in_transaction`. aiospanner has three other retry paths, and before this decision none of them set it:

- `ThreadedBackend.run_in_transaction`, which cannot use the client's loop because the unit of work is a coroutine and the client there is synchronous.
- `aiospanner.sqlalchemy.run_transaction`, whose unit of work is a SQLAlchemy session or connection, not a client transaction.
- Any retry written by hand over the DB-API or `Database.transaction()`.

Each attempt on those paths was an unrelated transaction for Spanner, with no added priority.

## Decision

1. **A transaction exposes its id, and a new one can name the transaction it retries.** `ReadWriteTransaction.transaction_id` returns the id Spanner assigned. `Backend.begin(options, retry_of=...)` starts a transaction that retries the given one.
2. **The backends set the private client field.** Both read `Transaction._transaction_id` and set `Transaction._multiplexed_session_previous_transaction_id`, only when the session is multiplexed. The client has no public way to do either from outside its loop.
3. **The link is explicit above the backend.** The DB-API connection does not remember an abort by itself. It tags `TransactionAbortedError.transaction_id`, and the caller sets `AsyncConnection.retry_of` before the next attempt. The next read-write transaction uses the value, and the end of that unit of work clears it whether it was used or not. `Database.transaction(retry_of=...)` does the same for the data API.
4. **`run_transaction` links each attempt through a connection execution option.** Every attempt takes its own connection, as before, and sets `retry_of` on it before its transaction begins: directly for an engine, and with `session.connection(execution_options=...)` for a session. SQLAlchemy resets the option when the connection returns to the pool.
5. **`NativeBackend.run_in_transaction` keeps using the client's loop**, which already sets the field.

## Alternatives considered

### Leave the retries unlinked

- Pros: no private client attributes.
- Cons: under contention on the same rows, a retried unit of work competes with new transactions on equal terms and can be aborted repeatedly until the retry deadline.
- Rejected: it is the behavior the Spanner documentation warns against, and `run_transaction` is the retry path most applications use.

### Have the DB-API connection link the next transaction automatically

- Pros: retries written by hand get the priority with no code.
- Cons: pooled connections are reused. After an abort the connection goes back to the pool, and the next transaction on it may be unrelated work that would wrongly get the priority of someone else's retry.
- Rejected: only the caller knows whether the next transaction is a retry.

### Keep one pooled connection for all the attempts of `run_transaction`

- Pros: the connection could carry the link from one attempt to the next without an execution option.
- Cons: it holds a pool connection during the wait between attempts, and a session bound to a connection instead of an engine behaves differently for code that uses `session.bind`.
- Rejected: the execution option links a new connection just as well.

### Run SQLAlchemy units of work inside the client's retry loop

- Pros: no private attributes; the client owns the whole retry.
- Cons: the client's loop creates the transaction and calls a function with it, while SQLAlchemy creates the DB-API transaction itself when a session begins. Inverting that control needs a second connection path through the dialect.
- Rejected: far more code and coupling than setting one field.

## Consequences

- Two more private attributes of `google-cloud-spanner` are in use, both in `backends/_common.py`. If an upgrade renames them, retries silently lose their priority: nothing fails at run time. The integration test `test_run_transaction_links_the_retry_to_the_aborted_transaction` reads the transaction options the client builds for Spanner and fails in that case.
- A session that routes to several engines has no single connection to take before its transaction begins. `run_transaction` leaves its retries unlinked, as before.
- A retry that reads, then runs DDL, then writes is linked only up to the DDL: applying DDL ends the read-write transaction, and the one that follows is new.
- A transaction aborted on its first statement has no id yet, so its retry is not linked. Spanner had not started that transaction, so there is no priority to inherit.
- The emulator cannot show the effect: it resolves conflicts at random. What is verified is that the retry carries the id in the options sent to Spanner, not that it is aborted less.
