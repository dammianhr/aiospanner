---
title: "aiospanner vs google-cloud-spanner and sqlalchemy-spanner"
description: "Compare aiospanner with google-cloud-spanner, its AsyncClient and sqlalchemy-spanner: what each does well and when to pick it for async Python."
---

# Alternatives and comparisons

aiospanner builds on the work of other Spanner libraries, and some of them fit some apps better. This page says what each one is, what it does well, what aiospanner does differently, and when to pick it instead.

The facts about other libraries come from the versions aiospanner was designed against: `google-cloud-spanner` 3.71 and `sqlalchemy-spanner` 1.20.1. [ADR-0001](../decisions/0001-architecture.md) records the findings.

## `google-cloud-spanner`, the synchronous client

The official Python client from Google. aiospanner runs on top of it.

**What it does well.** It covers the whole Spanner API: sessions, transactions with retries (`run_in_transaction`), mutations, `BatchWrite`, partitioned DML, the admin APIs and every Spanner type. It is stable and maintained by Google.

**What aiospanner does differently.**

- It gives you `await` instead of blocking calls. In an asyncio app the synchronous client blocks the event loop unless you move every call to a thread.
- It adds SQLAlchemy: models, the ORM, Core queries and reflection.
- It splits large mutation writes into commits under Spanner's limits. With the client, a write over 80,000 mutations fails and splitting it is your job.
- It translates errors to the PEP 249 hierarchy (`IntegrityError`, `ProgrammingError`...), keeping the client's exception as `__cause__`.

aiospanner's `threaded` backend uses this client in a bounded thread pool, so you can fall back to it without changing your code.

**Pick it instead** for synchronous code, for admin operations such as creating instances, and for Spanner features aiospanner does not expose, such as change streams.

## `AsyncClient` in `google-cloud-spanner`

A native asyncio version of the client, added in `google-cloud-spanner` 3.64 and marked experimental by Google.

**What it does well.** Real `await` all the way to gRPC, with the same concepts as the synchronous client.

**What aiospanner does differently.** aiospanner's default `native` backend is built on `AsyncClient`, so you get its async behavior plus:

- A SQLAlchemy 2.1 asyncio dialect, a DB-API and a data API on top.
- Retries that keep lock priority across attempts in every retry path, including SQLAlchemy's (see [ADR-0002](../decisions/0002-retry-priority.md)).
- A fallback: if the experimental client breaks, `?backend=threaded` switches to the stable client. Only one module of aiospanner imports `AsyncClient`, which keeps that fallback possible.

**Pick it instead** when you want the raw client API without SQL generation, and accept that its interface can change.

## `sqlalchemy-spanner`

The official SQLAlchemy dialect from Google, built on the synchronous DB-API `google.cloud.spanner_dbapi`.

**What it does well.** It is mature and covered by SQLAlchemy's compliance suite. Its DB-API retries aborted transactions by replaying the statements and comparing checksums of the results. It works with Alembic.

**What aiospanner does differently.**

- **Async.** `sqlalchemy-spanner` is synchronous and tied to the synchronous DB-API, so it cannot run as an asyncio dialect. aiospanner is an asyncio dialect (`create_async_engine`, `AsyncSession`).
- **Retries.** aiospanner does not replay statements. An abort raises `TransactionAbortedError`, and `run_transaction` runs your whole unit of work again. Replaying the unit is predictable: your code sees fresh data on each attempt, instead of failing when a replayed result differs.
- **Vector search.** aiospanner has a `Vector` column type, distance functions for exact and approximate search, vector index DDL and reflection. `sqlalchemy-spanner` has no vector types.
- **Dependencies.** `sqlalchemy-spanner` requires Alembic at install time. aiospanner needs only the Spanner client and SQLAlchemy.
- **Reflection.** aiospanner's reflected primary keys carry their name (`PK_<table>`). `sqlalchemy-spanner` 1.20.1 returns them without one, which breaks `alembic revision --autogenerate` from Alembic 1.18 on.
- **Schema changes.** aiospanner collects the DDL of a transaction and applies it as one schema change, and refuses DDL after DML in the same transaction instead of letting the commit fail.

**Pick it instead** for synchronous SQLAlchemy apps, or when you rely on the compliance-suite coverage. Alembic works with both libraries: aiospanner runs it through Alembic's async `env.py` ([Migrations with Alembic](../advanced/alembic.md)). [Migrate from sqlalchemy-spanner](../how-to/migrate-sqlalchemy-spanner.md) shows the changes when you move.

## `google.cloud.spanner_dbapi`

The synchronous PEP 249 DB-API in `google-cloud-spanner`, used by `sqlalchemy-spanner`.

**What it does well.** A familiar `connect()` / `cursor()` interface with transaction replay and client-side statement parsing.

**What aiospanner does differently.** `aiospanner.dbapi` is an async DB-API with the same shape (`await cursor.execute(...)`), written for the dialect. It types parameters from the SQLAlchemy statement instead of guessing them from the Python value, so a list of floats reaches a `FLOAT32` vector column as `ARRAY<FLOAT32>`. Wrapping `spanner_dbapi` in threads would need one thread per connection and keep its statement parsing in the path. See [Async DB-API](../advanced/dbapi.md).

**Pick it instead** for synchronous code that wants a DB-API.

## A hand-written client over gRPC

Some teams call the Spanner gRPC API directly, or wrap the client in their own helpers.

**What it does well.** Full control, no extra layers.

**What aiospanner does differently.** It already does the parts that tend to go wrong: assembling rows across streamed result chunks, retrying the whole transaction on `ABORTED` with backoff and lock priority, staying under the mutation limit per commit, typing parameters (`ARRAY<FLOAT32>` for vectors, `NUMERIC` for decimals), and translating errors. It is tested against the emulator on both backends.

**Pick it instead** when you need an RPC aiospanner does not expose.

## Spanner's PostgreSQL interface

A Spanner database can use the PostgreSQL dialect instead of GoogleSQL. PostgreSQL drivers and tools reach it through PGAdapter, a proxy that speaks the PostgreSQL wire protocol.

**What it does well.** You reuse PostgreSQL drivers and tools.

**What aiospanner does differently.** aiospanner renders GoogleSQL by default (`@param` binds, backtick quoting, `THEN RETURN`) and PostgreSQL-dialect SQL with `?dialect=postgresql` (`$1` binds, double quotes, `RETURNING`). It talks to Spanner directly, with no proxy to run. See [PostgreSQL-dialect databases](../advanced/postgresql.md).

**Pick it instead** if your application is not Python, or if you want a PostgreSQL driver's own features, such as `COPY` or `LISTEN`, which Spanner does not offer through aiospanner.

## Summary

| You need | Use |
|---|---|
| SQLAlchemy with asyncio on a GoogleSQL database | aiospanner |
| Vector search from SQLAlchemy | aiospanner |
| Bulk loads that respect the commit limits, from async code | aiospanner's data API |
| Synchronous SQLAlchemy | `sqlalchemy-spanner` |
| Alembic migrations on an asyncio engine | aiospanner with `aiospanner[alembic]` |
| Synchronous code, admin APIs or change streams | `google-cloud-spanner` |
| A PostgreSQL-dialect database from Python | aiospanner with `?dialect=postgresql` |
| A PostgreSQL-dialect database from another language or tool | PGAdapter with a PostgreSQL driver |
