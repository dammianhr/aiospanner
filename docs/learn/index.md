---
description: "Choose a path through the aiospanner docs: an asyncio ORM app, SQLAlchemy or Spanner basics, moving from another library, the data API and vector search."
---

# Choose your path

The documentation is organized by what you want to do. Find the description that fits you, and read its pages in order. Every path starts with the [quickstart](../index.md#example), which runs on the Spanner emulator in a minute.

## Build an asyncio app with the ORM { #build-an-asyncio-app-with-the-orm }

You write an application with SQLAlchemy models and `AsyncSession`, on FastAPI, a worker or a script.

1. [Quickstart](../index.md#example): one table, one write, one read.
2. [Async and Spanner](async.md): when async helps, and the rules the event loop adds.
3. [Spanner for SQLAlchemy users](spanner.md): what Spanner does differently from the databases you know.
4. The tutorial, chapters 1 to 5: [First steps](../tutorial/first-steps.md), [Models and tables](../tutorial/models.md), [Insert and query](../tutorial/crud.md), [Transactions and retries](../tutorial/transactions.md) and [Read-only and stale reads](../tutorial/reads.md).
5. [Use it in a web app](../tutorial/web-app.md) and [Test with the emulator](../tutorial/testing.md).
6. [Connect to Cloud Spanner](../advanced/cloud.md) and [Errors](../advanced/errors.md), before you deploy.

## Learn SQLAlchemy, not Spanner { #learn-sqlalchemy-not-spanner }

You know SQLAlchemy and have not used Spanner, so its transactions, keys and limits are the new part.

1. [Quickstart](../index.md#example).
2. [Spanner for SQLAlchemy users](spanner.md).
3. [Models and tables](../tutorial/models.md), [Transactions and retries](../tutorial/transactions.md) and [Read-only and stale reads](../tutorial/reads.md).
4. [Limits and unsupported features](../advanced/limitations.md): what the dialect does not do, and what surprises people.
5. [Type mapping](../reference/types.md) and [Schema options](../reference/schema-options.md).
6. [Apply schema changes](../how-to/schema-changes.md).

## Move from another Spanner library { #move-from-another-spanner-library }

You have an application on `sqlalchemy-spanner` or on the synchronous `google-cloud-spanner` client.

1. [Alternatives and comparisons](../about/alternatives.md): what changes and what stays.
2. The recipe for your library: [Migrate from sqlalchemy-spanner](../how-to/migrate-sqlalchemy-spanner.md) or [Migrate from the google-cloud-spanner client](../how-to/migrate-google-cloud-spanner.md).
3. [Async and Spanner](async.md): the rules the event loop adds.
4. [Transactions and retries](../tutorial/transactions.md): how an aborted transaction is retried.
5. [Apply schema changes](../how-to/schema-changes.md) and [Migrations with Alembic](../advanced/alembic.md).
6. [Backends](../advanced/backends.md): the asyncio client and its threaded fallback.

## Use the data API or the DB-API without the ORM { #use-the-data-api-or-the-db-api-without-the-orm }

You load data in bulk, run partitioned DML, or want a PEP 249 connection for another library. [Choose an API](#choose-an-api) compares the four ways in.

1. [Choose an API](#choose-an-api).
2. [First steps](../tutorial/first-steps.md): the emulator and the first connection.
3. [Bulk writes with the data API](../tutorial/data-api.md).
4. [Data API in depth](../advanced/data-api.md) and [Request priority and tags](../advanced/request-options.md).
5. [Async DB-API](../advanced/dbapi.md).
6. [Python API reference](../reference/index.md).

## Search by vector similarity { #search-by-vector-similarity }

You store embeddings and look up their nearest neighbors.

1. [Quickstart with vector search](../index.md#example-upgrade-vector-search).
2. [First steps](../tutorial/first-steps.md) and [Models and tables](../tutorial/models.md).
3. [Vector search](../tutorial/vector-search.md): the column type and the distance functions.
4. [Vector indexes](../tutorial/vector-indexes.md): approximate searches on large tables.
5. [Semantic search and RAG retrieval](../how-to/semantic-search.md): store text embeddings and retrieve the closest chunks.
6. [Measure vector recall](../how-to/vector-recall.md).
7. [Connect to Cloud Spanner](../advanced/cloud.md#run-vector-indexes-and-approximate-searches) and [Vector index options](../reference/schema-options.md#vector-index-options).

## Query a Spanner Graph { #query-a-spanner-graph }

You have, or want, a property graph in Spanner and you query it from Python with GQL.

1. [First steps](../tutorial/first-steps.md).
2. [Graph queries](../tutorial/graph-queries.md): `gql()` and `graph_table()` with bound parameters.
3. [Graph schema](../tutorial/graph-schema.md): declare a property graph in Python and let `create_all()` manage it.
4. [Migrations with Alembic](../advanced/alembic.md): create and change graphs in migrations.
5. [Limits and unsupported features](../advanced/limitations.md) and [Graph queries and schema](../reference/graph.md): what holds on Cloud Spanner and what only on the emulator.

## Test and run CI on the emulator { #test-and-run-ci-on-the-emulator }

You want tests that run without a Google Cloud project.

1. [First steps](../tutorial/first-steps.md): start the emulator.
2. [Test with the emulator](../tutorial/testing.md): the pytest plugin and its fixtures.
3. [Where the emulator differs from Cloud Spanner](../advanced/limitations.md#where-the-emulator-differs-from-cloud-spanner).
4. [Testing reference](../reference/testing.md).

## Choose an API { #choose-an-api }

aiospanner has four ways in. They share one connection configuration and one set of errors.

| API | Use it for | Aborted transactions | Start with |
|---|---|---|---|
| SQLAlchemy ORM (`AsyncSession`) | Application code with models | `run_transaction` runs the unit of work again | [Models and tables](../tutorial/models.md) |
| SQLAlchemy Core (`AsyncConnection`) | Queries and statements without models, and reflection | `run_transaction` | [Insert and query](../tutorial/crud.md) |
| Data API (`Database`) | Mutations, `BatchWrite`, partitioned DML and DDL, without SQLAlchemy | `run_in_transaction` runs the function again | [Bulk writes with the data API](../tutorial/data-api.md) |
| Async DB-API (`aiospanner.dbapi`) | A library that wants a PEP 249 connection | You write the loop and set `retry_of` | [Async DB-API](../advanced/dbapi.md) |

You can use more than one in one application; [Share one client between an engine and a Database](../advanced/backends.md#share-one-client-between-an-engine-and-a-database) shows how they share the Spanner client.

## Go deeper { #go-deeper }

- [Advanced User Guide](../advanced/index.md): one page per topic, to read when your application needs it.
- [How-to recipes](../how-to/index.md): short answers to specific tasks.
- [Reference](../reference/index.md): options, types and the Python API.
- [Use with coding agents](../agents.md): the rules that prevent most bugs, on one page.
