---
description: "Advanced guides for aiospanner: backends, engine and pool options, isolation, errors, query hints, Alembic, FastAPI, PostgreSQL and the data API."
---

# Advanced User Guide

These pages assume you finished the [tutorial](../tutorial/index.md): you can create an engine, define models, run transactions with `run_transaction` and load rows with the data API. Each page covers one topic in depth and stands on its own, so read the ones your application needs, in any order.

- [Backends](backends.md): choose between the asyncio client and the thread-pool client, share one client between an engine and a `Database`, and run in several event loops.
- [Engine and pool options](engine-options.md): the URL format and its options, `connect_args`, pool sizing, every execution option and how bound parameters are named.
- [Isolation, autocommit and partitioned DML](isolation.md): `SERIALIZABLE` and `REPEATABLE READ`, what `AUTOCOMMIT` does to each kind of statement, and table-wide updates.
- [Request priority and tags](request-options.md): set priorities and tags from SQLAlchemy and the data API, and find them in Spanner's statistics.
- [Data API in depth](data-api.md): results, streams, snapshots, interactive transactions, mutations, `BatchWrite`, partitioned DML and schema changes.
- [Async DB-API](dbapi.md): the PEP 249 driver under the dialect, for code that wants a DB-API connection.
- [Query hints](hints.md): force an index or add a statement hint.
- [Migrations with Alembic](alembic.md): run Alembic on both dialects and both backends, alter columns in Spanner's syntax, mix DDL and DML, and autogenerate.
- [FastAPI integration](fastapi.md): open the engine and the data API in the lifespan, give each request a session, and map database errors to HTTP status codes.
- [Errors](errors.md): what each error means and what to do about it.
- [SQLModel](sqlmodel.md): use SQLModel models, sessions and `run_transaction`.
- [Limits and unsupported features](limitations.md): what the dialect does not do, Spanner behaviors that surprise, and how the emulator differs from Cloud Spanner.
- [Connect to Cloud Spanner](cloud.md): move from the emulator to a real instance.

Tables of options, types and schema arguments are in the [Reference](../reference/index.md). If you start from an error message, [Troubleshoot an error](../how-to/troubleshooting.md) points to the page that explains it. [Choose your path](../learn/index.md) lists pages in reading order for each kind of project.
