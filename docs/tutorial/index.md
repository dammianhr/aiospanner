---
description: "Step-by-step aiospanner tutorial: build a music catalog on the Cloud Spanner emulator with SQLAlchemy, transactions, vector search, the data API and FastAPI."
---

# Tutorial - User Guide

This tutorial takes you from an empty Spanner emulator to a small music catalog: singers and albums with SQLAlchemy models, transactions that survive aborts, read-only and stale reads, vector search over song moods, bulk loads with the data API, a FastAPI app and tests that run against the emulator.

Each chapter is one task with one complete script. You can read the chapters in order or jump to the one you need: every page says what it expects and links to what it builds on.

## Who it is for { #who-it-is-for }

You write Python services and know the SQLAlchemy 2 ORM: declarative models with `Mapped`, `select()`, sessions. You do not need to know Spanner. The chapters explain each Spanner behavior that changes how you write the code, such as transactions that Spanner aborts and asks you to run again.

If `async` and `await` are new to you, read [Async and Spanner](../learn/async.md) first.

## What you need { #what-you-need }

- Python 3.11 or later.
- Docker, to run the Spanner emulator. No Google Cloud project or credentials are needed.
- aiospanner installed with the extras the chapters use:

    ```bash
    pip install "aiospanner[numpy,testing,fastapi]" httpx
    ```

    The `numpy` extra is only for the numpy part of [Vector search](vector-search.md), `testing` for [Test with the emulator](testing.md), and `fastapi` with `httpx` for [Use it in a web app](web-app.md).

## How to run the code { #how-to-run-the-code }

Every example is a complete file in the `docs_src/tutorial/` directory of the [repository](https://github.com/dammianhr/aiospanner/tree/main/docs_src/tutorial), and the documentation tests run each one against the emulator on both backends. Copy a file, or run it from a checkout:

```bash
python docs_src/tutorial/first_steps.py
```

The scripts read the database from the `DATABASE_URL` environment variable. [First steps](first-steps.md) starts the emulator, creates the `tutorial` database and sets that variable. Each script creates the tables it needs and clears their rows when it starts, so you can run any chapter alone and run it again with the same output.

## Chapters { #chapters }

1. [First steps](first-steps.md): start the emulator, create the tutorial database and run a first query.
2. [Models and tables](models.md): declare models with Spanner types and create the tables.
3. [Insert and query](crud.md): add, select, update and delete rows with sessions.
4. [Transactions and retries](transactions.md): run units of work that Spanner may abort.
5. [Read-only and stale reads](reads.md): read without locks, and read data as it was.
6. [Vector search](vector-search.md): store embeddings and find the nearest rows.
7. [Vector indexes](vector-indexes.md): create a vector index and run approximate searches.
8. [Graph queries](graph-queries.md): query a Spanner Graph with GQL and `GRAPH_TABLE`.
9. [Graph schema](graph-schema.md): declare a property graph and let `create_all()` manage it.
10. [Bulk writes with the data API](data-api.md): load and delete many rows without the ORM.
11. [Use it in a web app](web-app.md): one engine per app and one session per request in FastAPI.
12. [Test with the emulator](testing.md): pytest fixtures that give each test a fresh database.

After the tutorial, the [Advanced User Guide](../advanced/index.md) covers backends, engine options, request priority, the async DB-API and the limits of the dialect.
