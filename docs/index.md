---
description: "Async Cloud Spanner for Python: a SQLAlchemy 2.1 asyncio dialect, vector search (KNN, ANN), Spanner Graph queries with GQL, bulk writes and emulator fixtures."
---

# aiospanner

<p class="lead"><strong>Unofficial async Cloud Spanner for Python: a SQLAlchemy 2.1 asyncio dialect, vector search and bulk writes, on the official client.</strong></p>

---

**Documentation**: [dammianhr.github.io/aiospanner](https://dammianhr.github.io/aiospanner/)

**Source code**: [github.com/dammianhr/aiospanner](https://github.com/dammianhr/aiospanner)

aiospanner is an independent, unofficial project. It is not affiliated with, endorsed by or sponsored by Google. Cloud Spanner and Google Cloud are trademarks of Google LLC.

---

aiospanner lets you use [Cloud Spanner](https://cloud.google.com/spanner) from asyncio code the same way you use PostgreSQL or MySQL with SQLAlchemy: `create_async_engine`, `AsyncSession`, the ORM, Core and reflection. Next to the dialect, it gives you what SQL is a poor fit for in Spanner: mutations split under the commit limits, `BatchWrite`, partitioned DML and schema changes. It also adds the parts Spanner apps need and other libraries leave to you: vector search, transaction retries and emulator fixtures for pytest.

!!! warning "Status: experimental"
    Releases are published on [PyPI](https://pypi.org/project/aiospanner/). While the version is `0.x`, the API can change between minor releases. [Alembic migrations](advanced/alembic.md) work on both dialects, and [`aiospanner.fastapi`](advanced/fastapi.md) gives a FastAPI app its lifespan, sessions and error handlers.

## Requirements

- Python 3.11 or later.
- A Cloud Spanner database that uses the GoogleSQL dialect or, with [`?dialect=postgresql`](advanced/postgresql.md), the PostgreSQL dialect, or the [Spanner emulator](https://cloud.google.com/spanner/docs/emulator) in Docker for local work and tests.

## Install

Install it from PyPI:

```bash
pip install aiospanner
```

| Extra | Installs | Use it for |
|---|---|---|
| `numpy` | numpy | numpy arrays as vectors and query parameters |
| `testing` | pytest, pytest-asyncio | The pytest plugin in `aiospanner.testing` |
| `alembic` | Alembic | [Migrations](advanced/alembic.md) on both dialects |
| `fastapi` | FastAPI | The [FastAPI integration](advanced/fastapi.md) and the [web app example](tutorial/web-app.md) |

Install extras as `"aiospanner[numpy,testing]"`.

## Example

### Start the emulator

The example runs against the Spanner emulator, so it needs no Google Cloud project:

```bash
docker run -d -p 127.0.0.1:9010:9010 -p 127.0.0.1:9020:9020 gcr.io/cloud-spanner-emulator/emulator
export SPANNER_EMULATOR_HOST=localhost:9010
```

### Create it

Save this as `quickstart.py`:

```python title="quickstart.py" hl_lines="23 24 28 31 34"
--8<-- "index/quickstart.py"
```

### Run it

```console
$ python quickstart.py
['Ada']
```

### Check it

The script gives you:

- A throwaway database on the emulator, created and dropped by `aiospanner.testing`.
- An async engine from a `spanner+aiospanner:///projects/.../instances/.../databases/...` URL.
- A table created from an ORM model, with a UUID primary key generated in Python, the key shape Spanner recommends to avoid hotspots.
- A write in a read-write transaction and a read through an `AsyncSession`.

## Example upgrade: vector search

Give each singer a style embedding and find the closest ones to a query vector. Only the highlighted lines change:

```python title="quickstart.py" hl_lines="8 21 33-39 41-46"
--8<-- "index/quickstart_vector.py"
```

```console
$ python quickstart.py
Ada: 0.006
Joan: 0.037
```

What happened:

- `Vector(3)` became the column type `ARRAY<FLOAT32>(vector_length=>3)`, and `create_all` created it.
- The Python lists were sent as `ARRAY<FLOAT32>` values, the type of the column. Spanner rejects an untyped float list there, because it reads it as `ARRAY<FLOAT64>`.
- `cosine_distance(...)` rendered `COSINE_DISTANCE(singers.style, @param_1)`, with the query vector bound as a parameter, and checked that it has 3 finite numbers.

On a large table you would add a vector index and an approximate search: [Vector indexes](tutorial/vector-indexes.md) shows both.

## Use it on Cloud Spanner

Unset `SPANNER_EMULATOR_HOST` and put your own resource name in the URL:

```python
engine = create_async_engine(
    "spanner+aiospanner:///projects/my-project/instances/my-instance/databases/my-database"
)
```

The client authenticates with [Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials). The URL has no place for secrets: pass explicit credentials in `connect_args`. [Connect to Cloud Spanner](advanced/cloud.md) covers credentials, database roles and the instance edition vector indexes need, and the [security policy](security.md) explains how to use aiospanner safely.

## Before you write transactional code

Two Spanner behaviors differ from other databases and shape how you use aiospanner:

- A SQLAlchemy connection opens a read-write transaction by default, and its reads take locks. Use a [read-only connection](tutorial/reads.md) for work that only reads.
- Spanner aborts read-write transactions to resolve lock conflicts and expects you to run them again. Wrap units of work in [`run_transaction`](tutorial/transactions.md).

## Key features

- **Native async.** It runs on the asyncio client of `google-cloud-spanner`, so a query waits on the event loop, not in a thread. If that client misbehaves, switch to `ThreadedBackend` (the stable synchronous client in a bounded thread pool) by changing one URL option.
- **Fits any asyncio app.** FastAPI, Starlette, Litestar, aiohttp, background workers and plain `asyncio.run` scripts. All connections of an engine share one Spanner client and gRPC channel, so a pooled connection costs a small object, not a network connection.
- **SQLAlchemy 2.1, all of it.** Core, ORM, reflection, `INSERT ... THEN RETURN`, sequences, identity columns, and SQLModel models as they are.
- **Vector search built in.** A `Vector(n)` column type, exact (KNN) and approximate (ANN) distance functions, `CREATE VECTOR INDEX` from `Index(...)`, vector index reflection and numpy arrays as query vectors. Wrong arguments fail before the query reaches Spanner.
- **Retries that work with Spanner.** Spanner aborts transactions to resolve lock conflicts. `run_transaction` runs your unit of work again from the start, and each retry keeps the lock priority of the attempt it replaces.
- **Bulk writes without hitting limits.** The data API splits large writes into commits under 80,000 mutations and 100 MiB, and runs `BatchWrite`, partitioned DML and DDL.
- **Tests without a cloud project.** A pytest plugin creates and drops databases on the Spanner emulator. Vector indexes and ANN query rules work on the emulator too.
- **Two dependencies.** `google-cloud-spanner` and `sqlalchemy[asyncio]`. Everything else is an optional extra.

## How it differs from other Spanner libraries

| | aiospanner | `sqlalchemy-spanner` | `google-cloud-spanner` `AsyncClient` |
|---|---|---|---|
| asyncio | Native, with a threaded fallback | Synchronous | Native, marked experimental |
| SQLAlchemy | 2.1 asyncio dialect | Synchronous dialect over `spanner_dbapi` | None |
| Retry on abort | `run_transaction` reruns the unit of work, keeping lock priority | Statement replay with checksums in the DB-API | `run_in_transaction` on the client, without SQLAlchemy |
| Vector search | `Vector` type, distance functions, vector index DDL and reflection | No vector types | Raw SQL |
| Install-time dependencies | Spanner client and SQLAlchemy; Alembic is an extra | Also requires Alembic | Spanner client |

[Alternatives and comparisons](about/alternatives.md) explains each row and when another library is the better fit.

## Where next

Pick the path that fits you; [Choose your path](learn/index.md) lists the pages of each in order.

<div class="grid cards" markdown>

- :material-application-braces: **[Build an app with the ORM](learn/index.md#build-an-asyncio-app-with-the-orm)**

    Async and Spanner, then the tutorial from the first query to a web app and its tests.

- :material-database-search: **[Learn SQLAlchemy, not Spanner](learn/index.md#learn-sqlalchemy-not-spanner)**

    What Spanner does differently: transactions, keys, limits and types.

- :material-swap-horizontal: **[Move from another Spanner library](learn/index.md#move-from-another-spanner-library)**

    Recipes for `sqlalchemy-spanner` and the synchronous `google-cloud-spanner` client.

- :material-table-arrow-right: **[Use the data API or the DB-API](learn/index.md#use-the-data-api-or-the-db-api-without-the-orm)**

    Bulk writes, partitioned DML and a PEP 249 connection, without the ORM.

- :material-vector-line: **[Search by vector similarity](learn/index.md#search-by-vector-similarity)**

    The `Vector` column, distance functions and vector indexes.

- :material-book-open-variant: **[Reference](reference/index.md)**

    Options, type mapping, schema options and the Python API.

</div>

Also: [Advanced User Guide](advanced/index.md), [How-to recipes](how-to/index.md), [Test with the emulator](tutorial/testing.md), [Use with coding agents](agents.md) and [how to contribute](https://github.com/dammianhr/aiospanner/blob/main/CONTRIBUTING.md).

## License

Apache-2.0. See [LICENSE](https://github.com/dammianhr/aiospanner/blob/main/LICENSE).
