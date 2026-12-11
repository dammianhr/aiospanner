---
title: "Migrate from sqlalchemy-spanner to async SQLAlchemy"
description: "Move an application from sqlalchemy-spanner, Google's synchronous SQLAlchemy dialect, to the aiospanner asyncio dialect for Cloud Spanner."
---

# Migrate from sqlalchemy-spanner

This recipe moves an application from [sqlalchemy-spanner](https://github.com/googleapis/google-cloud-python/tree/main/packages/sqlalchemy-spanner), Google's synchronous SQLAlchemy dialect, to aiospanner's asyncio dialect. Your models and most queries stay as they are; what changes is the URL, the engine and session classes, how aborted transactions are retried, and a few execution options.

Before you start:

- aiospanner is asyncio only: the code that uses the database has to run in an event loop. If your application is synchronous and will stay so, sqlalchemy-spanner remains the right dialect.
- aiospanner needs Python 3.11 or later and SQLAlchemy 2.1.

## What changes { #what-changes }

The sqlalchemy-spanner column follows its [README](https://github.com/googleapis/google-cloud-python/tree/main/packages/sqlalchemy-spanner) and version 1.20.1, the version aiospanner was compared with in [ADR-0001](../decisions/0001-architecture.md). Check the README of the version you run.

| | sqlalchemy-spanner | aiospanner |
|---|---|---|
| URL | `spanner+spanner:///projects/<p>/instances/<i>/databases/<d>` | `spanner+aiospanner:///projects/<p>/instances/<i>/databases/<d>` |
| Engine | `create_engine(url)` | `create_async_engine(url)` |
| Sessions | `Session`, `sessionmaker` | `AsyncSession`, `async_sessionmaker`; every query is awaited |
| Aborted transactions | Retried by its DB-API, which replays the statements and compares checksums of their results | Raised as `sqlalchemy.exc.OperationalError`; `run_transaction` runs the whole unit of work again |
| Read-only transactions | `execution_options(read_only=True)` | The same |
| Stale reads | `execution_options(read_only=True, staleness={...})` | The same, except that `max_staleness` and `min_read_timestamp` need `isolation_level="AUTOCOMMIT"` instead of `read_only=True` |
| Request priority | `request_priority=RequestOptions.Priority.PRIORITY_MEDIUM` | `request_priority="medium"` (`"low"`, `"medium"` or `"high"`) |
| Isolation levels | `SERIALIZABLE` (default), `REPEATABLE READ`, `AUTOCOMMIT` | The same |
| Custom client | `connect_args={"client": client}` | No client object: `connect_args` with `credentials` and `client_options` |
| DDL in a transaction | Runs outside the transaction and is not rolled back | Collected and applied in one schema change at commit; a rollback discards DDL not yet applied; DDL after DML raises `ProgrammingError` |
| Vector search | No vector column type (1.20.1) | `Vector`, distance functions and vector index DDL |
| Alembic | Required at install time (1.20.1) | Optional: `pip install "aiospanner[alembic]"`; see [Migrations with Alembic](../advanced/alembic.md), which also says what to do with an `alembic_version` table that already exists |

## Change the URL and the engine { #change-the-url-and-the-engine }

Before:

```python
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

engine = create_engine(
    "spanner+spanner:///projects/my-project/instances/my-instance/databases/my-database"
)
Session = sessionmaker(engine)
```

After:

```python
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine(
    "spanner+aiospanner:///projects/my-project/instances/my-instance/databases/my-database"
)
sessions = async_sessionmaker(engine, expire_on_commit=False)
```

Create the engine inside the running event loop, at startup, and dispose it at shutdown with `await engine.dispose()`; see [Use aiospanner in other async applications](async-workloads.md).

The rest of the asyncio conversion is SQLAlchemy's, not Spanner's: `await` every `execute`, `scalars`, `commit` and `flush`, and load relationships eagerly, with `selectinload()` for example, because lazy loading cannot run inside `await`. See [Asynchronous I/O](https://docs.sqlalchemy.org/en/21/orm/extensions/asyncio.html) in the SQLAlchemy documentation.

## Wrap units of work in run_transaction { #wrap-units-of-work-in-run_transaction }

sqlalchemy-spanner retries an aborted transaction inside its DB-API: it runs the statements of the transaction again and compares checksums of their results with the first run, and fails the retry when they differ. aiospanner does not replay statements. An abort reaches your code as `sqlalchemy.exc.OperationalError` wrapping `aiospanner.TransactionAbortedError`, and `run_transaction` runs your whole function again, in a new session, with a higher lock priority:

Before:

```python
with Session() as session, session.begin():
    singer = session.scalars(select(Singer).where(Singer.name == "Ada")).one()
    singer.name = "Ada Lovelace"
```

After:

```python
from sqlalchemy.ext.asyncio import AsyncSession

from aiospanner.sqlalchemy import run_transaction


async def rename(session: AsyncSession) -> None:
    singer = (await session.scalars(select(Singer).where(Singer.name == "Ada"))).one()
    singer.name = "Ada Lovelace"


await run_transaction(sessions, rename)
```

The function can run more than once: move effects outside the database, such as sending an email, after `run_transaction` returns. [ADR-0001](../decisions/0001-architecture.md) records why aiospanner retries the unit of work instead of replaying statements.

## Map execution options { #map-execution-options }

- **Read-only and stale reads** keep their names. Where your code combines `read_only=True` with `max_staleness` or `min_read_timestamp`, switch to `isolation_level="AUTOCOMMIT"`: aiospanner raises `ProgrammingError` for those two in a read-only transaction, because Spanner allows them only in single reads. `exact_staleness` and `read_timestamp` work with either.
- **Request priority** takes a string instead of the `RequestOptions.Priority` enum: `"low"`, `"medium"` or `"high"`.
- **Tags** are available as `transaction_tag` and `request_tag` execution options; see [Request priority and tags](../advanced/request-options.md).

## Replace a custom client { #replace-a-custom-client }

aiospanner builds its own client and does not accept one. Pass what you configured on the client instead:

```python
engine = create_async_engine(
    url,
    connect_args={"credentials": credentials, "client_options": {"route_to_leader_enabled": False}},
)
```

The `client_options` mapping holds extra keyword arguments for the constructor of `google.cloud.spanner_v1.Client`, here `route_to_leader_enabled`. See [Engine and pool options](../advanced/engine-options.md#pass-credentials-and-client-options).

## Check schema changes { #check-schema-changes }

In aiospanner, DDL in a transaction is collected and applied in one schema change when the transaction commits, or before the next statement that is not DDL. Code that mixed DDL and DML in one transaction fails with `ProgrammingError` when the DDL would run after DML: commit the DML first. `metadata.create_all` inside `engine.begin()` creates every table in one schema change.

## Install both packages in one environment { #install-both-packages-in-one-environment }

During a migration you can keep both packages installed, for example to move services one at a time. Each one has its own URL scheme, and they do not take over each other's:

| URL scheme | Dialect |
|---|---|
| `spanner+spanner://` | `sqlalchemy-spanner` |
| `spanner+aiospanner://` | aiospanner |

aiospanner also registers the bare name `spanner`, which SQLAlchemy uses to check the `spanner_*` arguments of tables, columns and indexes, such as `spanner_interleave_in` or `spanner_storing`. `sqlalchemy-spanner` registers only `spanner.spanner`. With both installed, those arguments are checked against aiospanner's list, and two things follow:

- Every `spanner_*` argument that `sqlalchemy-spanner` documents is on that list, so models written for it keep working, and its DDL does not change.
- An argument that is on neither list raises `sqlalchemy.exc.ArgumentError`, which catches typos in an option name. With only `sqlalchemy-spanner` installed, the same argument produces a warning (`Can't validate argument`).

Do not use the bare `spanner://` URL: with aiospanner installed it selects the aiospanner dialect, which needs `create_async_engine`.

## Use what aiospanner adds { #use-what-aiospanner-adds }

- The [data API](../advanced/data-api.md) for bulk loads with mutations, `BatchWrite`, partitioned DML and schema changes without an ORM, on the same client as the engine.
- [Vector search](../tutorial/vector-search.md): `Vector` columns, distance functions and vector indexes.
- A [threaded backend](../advanced/backends.md) that runs the stable synchronous client in a thread pool, if the asyncio client of `google-cloud-spanner` gives you trouble.

## Related { #related }

- [Alternatives and comparisons](../about/alternatives.md)
- [Transactions and retries](../tutorial/transactions.md)
- [Apply schema changes](schema-changes.md)
- [Engine and pool options](../advanced/engine-options.md)
