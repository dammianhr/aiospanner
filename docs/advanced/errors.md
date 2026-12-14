---
title: "Handle Cloud Spanner errors in Python"
description: "How aiospanner raises Cloud Spanner errors as subclasses of aiospanner.Error, how they reach SQLAlchemy code and what to do about common ones."
---

# Errors

Every error that comes from Spanner is raised as a subclass of `aiospanner.Error`, whichever API you use. This page shows how the classes fit together, how they reach you through SQLAlchemy, and what to do about the errors you are most likely to see. If you start from a message, [Troubleshoot an error](../how-to/troubleshooting.md) points to the right page.

## How the classes fit together { #how-the-classes-fit-together }

The classes follow [PEP 249](https://peps.python.org/pep-0249/#exceptions), so SQLAlchemy recognizes them:

```text
aiospanner.Error
├── InterfaceError            wrong use of the API
└── DatabaseError             reported by Spanner
    ├── DataError
    ├── IntegrityError
    ├── InternalError
    ├── NotSupportedError
    ├── OperationalError
    │   └── TransactionAbortedError
    └── ProgrammingError

ValueError
├── aiospanner.ConfigurationError
└── aiospanner.InvalidVectorQueryError
```

Every class is importable from `aiospanner` and from `aiospanner.dbapi`, except the two `ValueError` subclasses, which are only in `aiospanner`. An error translated from the Spanner client keeps the original `google.api_core` or `google.auth` exception as `__cause__`.

`ConfigurationError` and `InvalidVectorQueryError` are not `aiospanner.Error`s: they describe a mistake in your code or configuration, found before any request reaches Spanner. Invalid arguments to the data API, such as `concurrency=0`, raise a plain `ValueError`.

`TransactionAbortedError` is a subclass of `OperationalError`, so catch it first when you handle both.

No error protects you from SQL built out of untrusted input. APIs such as `text()`, the data API's SQL methods and the DB-API cursor take SQL as written; [Values and identifiers](../security.md#values-and-identifiers) lists them and shows how to pass values as parameters instead.

## Catch errors raised through SQLAlchemy { #catch-errors-raised-through-sqlalchemy }

SQLAlchemy wraps a driver error in its own class of the same name and keeps the aiospanner error as `.orig`:

```python
from sqlalchemy import exc

try:
    async with sessions() as session, session.begin():
        session.add(Singer(id=singer_id, name="Ada Lovelace"))
except exc.IntegrityError as error:
    print(type(error.orig))  # <class 'aiospanner.errors.IntegrityError'>
```

To find an abort behind any exception, use `aiospanner.sqlalchemy.is_aborted(error)`: it returns the `TransactionAbortedError`, or `None`.

The two `ValueError` subclasses are not wrapped: `ConfigurationError` from a connection and `InvalidVectorQueryError` from building a query reach you as they are.

## What each error means and what to do { #what-each-error-means-and-what-to-do }

### `OperationalError` wrapping `TransactionAbortedError` { #operationalerror-wrapping-transactionabortederror }

**Cause:** Spanner aborted a read-write transaction to resolve a lock conflict with another one. It expects you to run the whole transaction again. After the abort, the transaction is unusable: every statement and the commit raise the same error until you roll back.

**What to do:** run units of work with `run_transaction` (SQLAlchemy) or `run_in_transaction` (data API); they retry from the start, with a wait and a higher lock priority on each attempt. To write the loop yourself, see the tutorial's [transactions chapter](../tutorial/transactions.md).

When retries run out, after `timeout` seconds (120 by default) or `max_attempts`, the last abort is raised. Frequent aborts mean many transactions write, or read in read-write transactions, the same rows: move reads that do not need locks to read-only connections, keep transactions short, and avoid sequential keys that concentrate writes on one key range.

### `IntegrityError` { #integrityerror }

**Cause:** a duplicate primary key or unique index entry, a foreign key, check constraint or `NOT NULL` violation.

**What to do:** fix the data, or use `insert_or_update` instead of `insert` when the row may exist. When a data API write that was split into several commits fails, `error.partial_result` tells you what was written; see [Find out what a failed write applied](data-api.md#find-out-what-a-failed-write-applied).

### `ProgrammingError` { #programmingerror }

**Cause**, one of:

- Invalid SQL, or an unknown table, column or index.
- A schema change that creates an object whose name is taken (`Duplicate name in schema`).
- Missing permission (`PERMISSION_DENIED`), or a database that does not exist.
- An `update` mutation for a row that does not exist.
- An operation the connection state does not allow: DML or DDL on a read-only connection, DDL after DML in one transaction, `max_staleness` or `min_read_timestamp` outside a single read, a savepoint.

**What to do:** the message names the problem. For permissions, check the IAM roles of the identity your credentials belong to, and the `database_role` if you use fine-grained access control; see [Connect to Cloud Spanner](cloud.md).

### `DataError` { #dataerror }

**Cause:** a value out of range for its column, or longer than the column allows.

**What to do:** validate or truncate values before you write them.

### `OperationalError`, not an abort { #operationalerror-not-an-abort }

**Cause:** Spanner is unavailable, a deadline passed, a quota is exhausted, or `google.auth` failed. Authentication errors add a hint to the message:

| Message contains | Cause | What to do |
|---|---|---|
| `(set up Application Default Credentials or pass credentials in the configuration)` | No credentials were found when the client was created: at `Database.open()`, or at the first connection of an engine | Run `gcloud auth application-default login`, attach a service account, or pass `credentials` |
| `(the credentials could not be refreshed; they may be expired or revoked)` | The credentials stopped working | Renew them |
| `(could not reach the credentials endpoint)` | The metadata server or token endpoint is unreachable | Check the network from where the code runs |

**What to do** for the others: retry later, with backoff. A deadline on a large query can mean it needs an index.

### `ConfigurationError` { #configurationerror }

**Cause:** an invalid database path, an unknown backend or dialect, `max_workers` below 1, or an emulator setting that contradicts `SPANNER_EMULATOR_HOST`. The last one is raised when the backend opens: the Spanner client reads the variable itself and ignores any other host, so aiospanner refuses to open a connection that would go somewhere other than the configuration says.

| Message starts with | Cause |
|---|---|
| `SPANNER_EMULATOR_HOST is set to '...' but the configuration has no emulator_host` | The variable is present, even empty, and the configuration has no emulator host, for example because it was built before the variable was set |
| `SPANNER_EMULATOR_HOST is set to '...' but the configuration has emulator_host='...'` | The variable and `emulator_host` name different hosts |

**What to do:** to reach Cloud Spanner, unset `SPANNER_EMULATOR_HOST`. To use the emulator, set the variable and leave `emulator_host` unset, or make both the same. In an engine URL, an invalid path or backend is reported as `sqlalchemy.exc.ArgumentError` by `create_async_engine`; see [Engine and pool options](engine-options.md#write-the-url).

### `InvalidVectorQueryError` { #invalidvectorqueryerror }

**Cause:** a distance function got arguments Spanner would reject: a value that is not a vector, the wrong number of dimensions, a zero vector for cosine distance, or a wrong set of search options for an approximate search. It is raised when you build the expression.

**What to do:** the message names the argument. The tutorial's [vector search chapter](../tutorial/vector-search.md) lists the rules.

### `InterfaceError` { #interfaceerror }

**Cause:** the API was used in a way that cannot work: a backend that is not open, a connection that is closed, a transaction that already ended, or an unknown connection option.

**What to do:** open a `Database` before you use it, and do not keep a transaction object after its block ends.

### `NotSupportedError` and `InternalError` { #notsupportederror-and-internalerror }

`NotSupportedError` means Spanner, or aiospanner, does not support the operation; change stream queries raise it. `InternalError` means Spanner reported an internal error: retry, and report it to Google if it persists.

### `DatabaseError: BatchWrite failed for groups [...]` { #databaseerror-batchwrite-failed-for-groups }

**Cause:** some groups of a `batch_write` failed; the others may have committed.

**What to do:** pass `raise_on_error=False` to get every result and resend only the failed groups. See [Load unrelated rows with BatchWrite](data-api.md#load-unrelated-rows-with-batchwrite).

## Errors that come from SQLAlchemy { #errors-that-come-from-sqlalchemy }

| What you see | Cause | What to do |
|---|---|---|
| `sqlalchemy.exc.TimeoutError: QueuePool limit ... reached` | Every pooled connection is in use and none came back within `pool_timeout` | Raise `pool_size` and `max_overflow`; see [Size the connection pool](engine-options.md#size-the-connection-pool) |
| `sqlalchemy.exc.CompileError` | A construct Spanner does not have, such as a `TIME` column or an explicit `SetTableComment` | See [Limits and unsupported features](limitations.md) |
| `sqlalchemy.exc.InvalidRequestError: Can't use stream or stream_scalars ...` | The dialect has no server-side cursors | Use `execute`, or `Database.stream` for large results |
| `RuntimeError: Event loop is closed` | An engine created in one event loop was used in another | Create one engine per event loop; see [Backends](backends.md#run-in-more-than-one-event-loop) |

## Related { #related }

- [Errors reference](../reference/errors.md)
- [Transactions and retries](../tutorial/transactions.md)
- [Limits and unsupported features](limitations.md)
- [Connect to Cloud Spanner](cloud.md)
