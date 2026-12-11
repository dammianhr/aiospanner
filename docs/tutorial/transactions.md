---
description: "Run Cloud Spanner read-write transactions from async Python with run_transaction, which reruns aborted transactions and keeps their lock priority."
---

# Transactions and retries

Twenty buyers try to buy tickets for the same concert at the same moment. Spanner aborts some of their transactions to resolve the conflicts, and `run_transaction` runs each aborted one again until every buyer has a ticket:

```python title="docs_src/tutorial/transactions.py" hl_lines="30-35 38-43 57-58 60"
--8<-- "tutorial/transactions.py"
```

It needs the emulator and `DATABASE_URL` from [First steps](first-steps.md).

## Run it { #run-it }

```bash
python docs_src/tutorial/transactions.py
```

```text
Tickets left: 90
```

The concert starts with 100 tickets, 20 buyers take one each, and `add_tickets` adds 10: 100 - 20 + 10 = 90. Without retries, the aborted purchases would fail and fewer tickets would be sold.

## Why Spanner aborts transactions { #why-spanner-aborts-transactions }

A SQLAlchemy connection or session opens a Spanner read-write transaction, even when it only runs `SELECT`. Its reads take shared locks that it holds until it commits or rolls back. When two transactions conflict over the same rows, Spanner aborts one of them and expects the client to run the whole transaction again.

Here, every buyer reads the concert row and then writes it. While one buyer holds the lock, the others conflict, and Spanner aborts some of them.

An abort raises `sqlalchemy.exc.OperationalError` wrapping `aiospanner.TransactionAbortedError`. After it, the transaction cannot be used: every later statement and the commit raise the same error until you roll back. Running the last statement again does not help; only the whole unit of work, from its first read, can run again.

## Retry with run_transaction { #retry-with-run_transaction }

`run_transaction` from `aiospanner.sqlalchemy` takes a session factory and a function, the unit of work. It opens a session, starts a transaction, calls the function, commits, and runs everything again from the start when Spanner aborts the transaction:

```python title="docs_src/tutorial/transactions.py"
--8<-- "tutorial/transactions.py:30:35"
```

```python title="docs_src/tutorial/transactions.py"
--8<-- "tutorial/transactions.py:57:58"
```

It returns what the function returned in the attempt that committed. Between attempts it waits: the delay Spanner suggests, or an exponential backoff when Spanner suggests none.

### Rules for the unit of work { #rules-for-the-unit-of-work }

- **It can run more than once.** Do not send emails, call other services, or change variables outside it. Do those after `run_transaction` returns.
- **It must not commit or roll back.** `run_transaction` does both.
- **It gets a new session on each attempt.** Objects loaded in an aborted attempt are not reused, so it reads fresh data every time.
- **Other errors are not retried.** When the concert is sold out, `buy_ticket` raises `LookupError`. `run_transaction` rolls back and raises it immediately.

### Pass an engine for Core statements { #pass-an-engine-for-core-statements }

Pass an engine instead of a session factory, and the function receives an `AsyncConnection`:

```python title="docs_src/tutorial/transactions.py"
--8<-- "tutorial/transactions.py:38:43"
```

```python title="docs_src/tutorial/transactions.py"
--8<-- "tutorial/transactions.py:60:60"
```

### Limit the retries { #limit-the-retries }

Retries stop after `timeout` seconds, 120 by default. A unit of work that is still aborted then raises the last abort. To also cap the number of attempts, pass `max_attempts`:

```python
await run_transaction(sessions, buy_ticket, timeout=10, max_attempts=5)
```

When the retries run out, `run_transaction` raises `sqlalchemy.exc.OperationalError`. `is_aborted(error)` from `aiospanner.sqlalchemy` returns the `TransactionAbortedError` behind it, or `None` for any other error.

### Retries keep their place in line { #retries-keep-their-place-in-line }

Each retry tells Spanner which transaction it replaces, and Spanner raises the lock priority of the retry. A unit of work that lost a conflict is then less likely to lose the next one. [ADR-0002](../decisions/0002-retry-priority.md) explains how this works.

A session that routes to several engines, through `binds`, is the exception: its retries run, without the added priority.

## Write the retry loop yourself { #write-the-retry-loop-yourself }

When a unit of work does not fit in one function, write the loop. `is_aborted` tells an abort from other errors, and the `retry_of` execution option passes the id of the aborted transaction to the next attempt, before its transaction begins:

```python title="docs_src/tutorial/transactions_manual.py" hl_lines="35-51"
--8<-- "tutorial/transactions_manual.py"
```

```bash
python docs_src/tutorial/transactions_manual.py
```

```text
Tickets left: 99
```

This loop has no deadline and no wait between attempts; `run_transaction` has both. Prefer `run_transaction` unless you need the control.

## Recap { #recap }

- Every SQLAlchemy connection and session is a Spanner read-write transaction whose reads take locks.
- Spanner aborts conflicting transactions and expects the whole unit of work to run again.
- `run_transaction(sessions, fn)` retries a unit of work with a new session per attempt; pass an engine to get an `AsyncConnection`.
- The unit of work must not commit and must not have effects outside the database.
- Retries stop after `timeout` (120 seconds) or `max_attempts`, and keep a higher lock priority.

Next: [Read-only and stale reads](reads.md).
