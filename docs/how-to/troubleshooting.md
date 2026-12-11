---
description: "Find the Cloud Spanner error you see from Python and follow the link to its cause and what to do about it."
---

# Troubleshoot an error

Find the error you see, then follow the link to the page that explains the cause and what to do. This page only points; each explanation lives in one place. For how the exception classes fit together, see [Errors](../advanced/errors.md).

## Connecting and configuring { #connecting-and-configuring }

| What you see | Where it is explained |
|---|---|
| `OperationalError` ... `503 failed to connect to all addresses` | [First steps: when it does not work](../tutorial/first-steps.md#when-it-does-not-work) |
| `ProgrammingError` ... `404 Database not found` | [First steps: when it does not work](../tutorial/first-steps.md#when-it-does-not-work) |
| `KeyError: 'DATABASE_URL'` | [First steps: when it does not work](../tutorial/first-steps.md#when-it-does-not-work) |
| `ConfigurationError: SPANNER_EMULATOR_HOST is set to '...' but the configuration has ...` | [Errors: ConfigurationError](../advanced/errors.md#configurationerror) |
| `sqlalchemy.exc.ArgumentError` from `create_async_engine` | [Errors: ConfigurationError](../advanced/errors.md#configurationerror) |
| `OperationalError` that mentions Application Default Credentials, credentials that could not be refreshed, or the credentials endpoint | [Errors: OperationalError, not an abort](../advanced/errors.md#operationalerror-not-an-abort) |
| `ProgrammingError` with `PERMISSION_DENIED` | [Errors: ProgrammingError](../advanced/errors.md#programmingerror) and [Connect to Cloud Spanner](../advanced/cloud.md#authenticate) |
| `InterfaceError: invalid connection option` | [Engine and pool options](../advanced/engine-options.md#pass-credentials-and-client-options) |

## Transactions and writes { #transactions-and-writes }

| What you see | Where it is explained |
|---|---|
| `OperationalError` wrapping `TransactionAbortedError`, or `TransactionAbortedError` itself | [Errors](../advanced/errors.md#operationalerror-wrapping-transactionabortederror) and the tutorial's [transactions chapter](../tutorial/transactions.md) |
| `IntegrityError` | [Errors: IntegrityError](../advanced/errors.md#integrityerror) and [CRUD: when a write fails](../tutorial/crud.md#when-a-write-fails) |
| `DataError` | [Errors: DataError](../advanced/errors.md#dataerror) |
| `ProgrammingError` for DDL after DML, or for DML or DDL on a read-only connection | [Errors: ProgrammingError](../advanced/errors.md#programmingerror) and [Limits and unsupported features](../advanced/limitations.md#spanner-behaviors-that-surprise) |
| `ProgrammingError: Duplicate name in schema` | [Errors: ProgrammingError](../advanced/errors.md#programmingerror) and [Apply schema changes](schema-changes.md) |
| `DatabaseError: BatchWrite failed for groups [...]` | [Errors](../advanced/errors.md#databaseerror-batchwrite-failed-for-groups) |
| `ValueError` from a data API write with `atomic=True` | [Data API: when it fails](../tutorial/data-api.md#when-it-fails) |
| A commit that fails for too many mutations | [Limits and unsupported features](../advanced/limitations.md#spanner-behaviors-that-surprise) |
| `InterfaceError` for a closed connection or a transaction that already ended | [Errors: InterfaceError](../advanced/errors.md#interfaceerror) |

## Queries, models and the event loop { #queries-models-and-the-event-loop }

| What you see | Where it is explained |
|---|---|
| `sqlalchemy.exc.TimeoutError: QueuePool limit ... reached` | [Errors: errors that come from SQLAlchemy](../advanced/errors.md#errors-that-come-from-sqlalchemy) and [Size the connection pool](../advanced/engine-options.md#size-the-connection-pool) |
| `sqlalchemy.exc.CompileError` | [Errors: errors that come from SQLAlchemy](../advanced/errors.md#errors-that-come-from-sqlalchemy) and, for a vector index, [When an index is rejected](../tutorial/vector-indexes.md#when-an-index-is-rejected) |
| `sqlalchemy.exc.InvalidRequestError: Can't use stream or stream_scalars` | [Errors: errors that come from SQLAlchemy](../advanced/errors.md#errors-that-come-from-sqlalchemy) |
| `RuntimeError: Event loop is closed` | [Run in more than one event loop](../advanced/backends.md#run-in-more-than-one-event-loop) and [Use aiospanner in other async applications](async-workloads.md) |
| `InvalidVectorQueryError` | [Errors: InvalidVectorQueryError](../advanced/errors.md#invalidvectorqueryerror) |
| Spanner rejects a list of floats for a `FLOAT32` vector column | [Limits and unsupported features](../advanced/limitations.md#spanner-behaviors-that-surprise) |
| A statement with `OFFSET` and no `LIMIT`, or `UPDATE` or `DELETE` with no `WHERE`, fails in text SQL | [Limits and unsupported features](../advanced/limitations.md#spanner-behaviors-that-surprise) |
| `A value is required for bind parameter 'Person'` (or `Owns`) from a GQL statement written with `text()` | [Graph queries: write GQL with gql()](../tutorial/graph-queries.md#write-gql-with-gql) |
| A `WHERE` of the outer query on a `graph_table()` column fails with `Failed to find column` on the emulator | [Graph queries: limits of GRAPH_TABLE](../tutorial/graph-queries.md#limits-of-graph-table) |
| `CommandError: cannot drop the table ...: the property graph ... uses it` from a migration | [Migrations with Alembic: property graphs](../advanced/alembic.md#property-graphs) |
| The emulator stops answering after `DROP TABLE` or `DROP COLUMN` | [Limits and unsupported features](../advanced/limitations.md): a property graph uses it; drop the graph first |
| An attribute of a model fails to load after a commit | [CRUD: open sessions](../tutorial/crud.md#open-sessions) |

## Tests { #tests }

| What you see | Where it is explained |
|---|---|
| Tests skipped with `SPANNER_EMULATOR_HOST is not set` | [Test with the emulator: mark emulator tests](../tutorial/testing.md#mark-emulator-tests) |
| `ProgrammingError` ... `Unsupported hint` on the emulator | [Hints: add a statement hint](../advanced/hints.md#add-a-statement-hint) |
| A test passes on the emulator and fails on Cloud Spanner, or the other way around | [Where the emulator differs from Cloud Spanner](../advanced/limitations.md#where-the-emulator-differs-from-cloud-spanner) |

When the error is not here, the [error table](../advanced/errors.md#what-each-error-means-and-what-to-do) lists every exception class aiospanner raises, and [Limits and unsupported features](../advanced/limitations.md) lists what Spanner or aiospanner does not support.
