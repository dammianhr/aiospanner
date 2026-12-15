<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dammianhr/aiospanner/main/docs/assets/brand/isotype-dark.svg">
    <img src="https://raw.githubusercontent.com/dammianhr/aiospanner/main/docs/assets/brand/isotype.svg" alt="The aiospanner isotype" width="96">
  </picture>
</p>

# aiospanner

[![PyPI](https://img.shields.io/pypi/v/aiospanner)](https://pypi.org/project/aiospanner/)
[![Python versions](https://img.shields.io/pypi/pyversions/aiospanner)](https://pypi.org/project/aiospanner/)
[![CI](https://github.com/dammianhr/aiospanner/actions/workflows/ci.yml/badge.svg)](https://github.com/dammianhr/aiospanner/actions/workflows/ci.yml)
[![License](https://img.shields.io/pypi/l/aiospanner)](https://github.com/dammianhr/aiospanner/blob/main/LICENSE)

Unofficial async Python toolkit for [Cloud Spanner](https://cloud.google.com/spanner). It gives you a SQLAlchemy 2.1 asyncio dialect (`spanner+aiospanner`) for GoogleSQL and PostgreSQL-dialect databases, **vector search** (a `Vector` column type, KNN and ANN queries, vector indexes), **Spanner Graph** queries with GQL, and a data API for the bulk work that SQL is a poor fit for: mutations, `BatchWrite`, partitioned DML and schema changes.

It runs on the official `google-cloud-spanner` client and depends only on that package and `sqlalchemy[asyncio]`. SQLAlchemy lists it among its [external dialects](https://docs.sqlalchemy.org/en/21/dialects/index.html#external-dialects).

> aiospanner is an independent, unofficial project. It is not affiliated with, endorsed by or sponsored by Google. Cloud Spanner and Google Cloud are trademarks of Google LLC.

**Documentation: [dammianhr.github.io/aiospanner](https://dammianhr.github.io/aiospanner/)**

- **Native async**: the asyncio Spanner client by default, with a threaded fallback behind one URL option.
- **Fits any asyncio app**: FastAPI, Starlette, Litestar, aiohttp, workers and scripts. Connections of an engine share one client and gRPC channel.
- **SQLAlchemy 2.1**: Core, ORM, reflection, `THEN RETURN`, sequences, identity columns and SQLModel, on GoogleSQL and PostgreSQL-dialect databases.
- **Vector search**: a `Vector(n)` column type, exact and approximate distance functions, vector index DDL and reflection, numpy support.
- **Spanner Graph**: `gql()` and `graph_table()` for GQL queries with bound parameters, `PropertyGraph` to declare a graph next to its tables, reflection, and Alembic operations and autogenerate for graphs (GoogleSQL, Enterprise edition).
- **Retries that work with Spanner**: `run_transaction` reruns aborted units of work and keeps their lock priority.
- **Tests without a cloud project**: a pytest plugin and emulator helpers.

## Status

Experimental. Releases are published on [PyPI](https://pypi.org/project/aiospanner/). While the version is `0.x`, the API can change between minor releases.

<!-- --8<-- [start:status] -->

| Area | State |
|---|---|
| SQLAlchemy dialect: Core, ORM, reflection, `THEN RETURN`, sequences and identity columns | Implemented |
| Async DB-API (`aiospanner.dbapi`) | Implemented |
| Data API (`aiospanner.Database`) | Implemented |
| Native and threaded backends | Implemented |
| `Vector` column type and vector index reflection | Implemented |
| pytest plugin and emulator helpers (`aiospanner.testing`) | Implemented |
| Vector search helpers: distance functions and vector index DDL | Implemented |
| PostgreSQL-dialect databases (`?dialect=postgresql`) in the dialect, the DB-API and the data API | Implemented; tested on Cloud Spanner and the emulator (the emulator does not enforce ANN query rules) |
| Spanner Graph: GQL queries, `PropertyGraph` schema objects, reflection, Alembic operations and autogenerate | Implemented on GoogleSQL; tested on the emulator; reflection and autogenerate of graphs were confirmed on one Cloud Spanner run for the forms of the contract tests |
| Alembic migrations (`aiospanner[alembic]`): async `env.py`, GoogleSQL and PostgreSQL | Implemented |
| FastAPI integration (`aiospanner[fastapi]`): lifespan, session dependencies and error handlers | Implemented |

<!-- --8<-- [end:status] -->

## Install

aiospanner needs Python 3.11 or later. Install it from PyPI:

```bash
pip install aiospanner
```

Extras, installed as `"aiospanner[numpy]"`:

- `numpy`: bind numpy arrays as vectors and query parameters.
- `testing`: the pytest plugin in `aiospanner.testing` (installs `pytest` and `pytest-asyncio`).
- `alembic`: Alembic migrations on both dialects; see [Migrations with Alembic](https://dammianhr.github.io/aiospanner/advanced/alembic/).
- `fastapi`: the `aiospanner.fastapi` lifespan, dependencies and error handlers; see [FastAPI integration](https://dammianhr.github.io/aiospanner/advanced/fastapi/).

Runnable examples are in [`examples/`](https://github.com/dammianhr/aiospanner/tree/main/examples): a FastAPI app and an Alembic project, both of which run against the emulator.

To work on aiospanner itself, install it from a checkout as described in [CONTRIBUTING.md](https://github.com/dammianhr/aiospanner/blob/main/CONTRIBUTING.md).

## Quick start

This example runs against the Spanner emulator, so it needs no Google Cloud project. Start the emulator with Docker and point the client at it:

```bash
docker run -d -p 127.0.0.1:9010:9010 -p 127.0.0.1:9020:9020 gcr.io/cloud-spanner-emulator/emulator
```

From a checkout, `docker compose -f docker/compose.yml up -d` starts the emulator version the tests use, pinned in [docker/compose.yml](https://github.com/dammianhr/aiospanner/blob/main/docker/compose.yml).

```bash
export SPANNER_EMULATOR_HOST=localhost:9010
```

Save this as `quickstart.py` and run it with `python quickstart.py`:

```python
import asyncio
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.testing import create_database, drop_database


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str]


async def main() -> None:
    path = await create_database()  # a throwaway database on the emulator
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            session.add(Singer(name="Ada"))

        async with sessions() as session:
            print((await session.scalars(select(Singer.name))).all())
    finally:
        await engine.dispose()
        await drop_database(path)


asyncio.run(main())
```

It prints `['Ada']`.

To use a real database, unset `SPANNER_EMULATOR_HOST` and put your own resource name in the URL:

```python
engine = create_async_engine(
    "spanner+aiospanner:///projects/my-project/instances/my-instance/databases/my-database"
)
```

The client authenticates with [Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials). To pass explicit credentials, use `connect_args={"credentials": credentials}`.

## Vector search and Spanner Graph

Vector search and graph queries are plain SQLAlchemy statements. These snippets are excerpts of tested scripts: [Vector search](https://dammianhr.github.io/aiospanner/tutorial/vector-search/) and [Graph queries](https://dammianhr.github.io/aiospanner/tutorial/graph-queries/) run them end to end on the emulator.

Find the songs closest to an embedding with cosine distance (`mood` is a `Vector(3)` column; real embeddings have hundreds of dimensions):

```python
from aiospanner.sqlalchemy import cosine_distance

distance = cosine_distance(Song.mood, [1.0, 0.0, 0.6]).label("distance")
nearest = select(Song.title, distance).where(Song.mood.is_not(None)).order_by(distance).limit(3)
rows = (await session.execute(nearest)).all()
```

Query a Spanner Graph with GQL, with bound parameters:

```python
from aiospanner.sqlalchemy import gql

owned = gql(
    "GRAPH FinGraph MATCH (:Person {id: @id})-[:Owns]->(a:Account) RETURN a.id AS id, a.nick AS nick",
    id=1,
)
rows = (await conn.execute(owned)).all()
```

[Vector indexes](https://dammianhr.github.io/aiospanner/tutorial/vector-indexes/) cover approximate nearest neighbors (ANN), [Graph schema](https://dammianhr.github.io/aiospanner/tutorial/graph-schema/) declares a property graph in Python, and [Measure vector recall](https://dammianhr.github.io/aiospanner/how-to/vector-recall/) checks an ANN index against exact search.

## Before you write transactional code

Two Spanner behaviors differ from other databases and shape how you use the dialect:

- A SQLAlchemy connection opens a read-write transaction by default, and its reads take locks. Use a read-only connection for work that only reads.
- Spanner aborts read-write transactions to resolve lock conflicts and expects you to run them again. Wrap units of work in `run_transaction`.

[Transactions and retries](https://dammianhr.github.io/aiospanner/tutorial/transactions/) and [Read-only and stale reads](https://dammianhr.github.io/aiospanner/tutorial/reads/) cover both.

## Documentation

[Choose your path](https://dammianhr.github.io/aiospanner/learn/) on the [documentation site](https://dammianhr.github.io/aiospanner/) lists what to read for your kind of project. The site has a tutorial, an advanced user guide, how-to recipes, the API reference and a [comparison with other Spanner libraries](https://dammianhr.github.io/aiospanner/about/alternatives/). Its sources are in [`docs/`](https://github.com/dammianhr/aiospanner/tree/main/docs), and every example is a tested file in [`docs_src/`](https://github.com/dammianhr/aiospanner/tree/main/docs_src).

- [ARCHITECTURE.md](https://github.com/dammianhr/aiospanner/blob/main/ARCHITECTURE.md): layers, where each thing lives and the invariants.
- [CONTRIBUTING.md](https://github.com/dammianhr/aiospanner/blob/main/CONTRIBUTING.md): development setup, tests and conventions.

## Security

To report a vulnerability, see [SECURITY.md](https://github.com/dammianhr/aiospanner/blob/main/SECURITY.md). It also explains which APIs take SQL as written and must never receive untrusted input.

## License

Apache-2.0. See [LICENSE](https://github.com/dammianhr/aiospanner/blob/main/LICENSE).
