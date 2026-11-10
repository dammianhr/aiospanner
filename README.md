# aiospanner

Async toolkit for [Cloud Spanner](https://cloud.google.com/spanner). It gives you a SQLAlchemy 2.1 asyncio dialect (`spanner+aiospanner`) and a data API for the bulk work that SQL is a poor fit for: mutations, `BatchWrite`, partitioned DML and schema changes.

It runs on the official `google-cloud-spanner` client and depends only on that package and `sqlalchemy[asyncio]`.

## Status

Experimental. The package is not published and its API can change.

| Area | State |
|---|---|
| SQLAlchemy dialect: Core, ORM, reflection, `THEN RETURN`, sequences and identity columns | Implemented |
| Async DB-API (`aiospanner.dbapi`) | Implemented |
| Data API (`aiospanner.Database`) | Implemented |
| Native and threaded backends | Implemented |
| `Vector` column type and vector index reflection | Implemented |
| pytest plugin and emulator helpers (`aiospanner.testing`) | Implemented |
| Vector search helpers: distance functions and vector index DDL | Not implemented |
| Alembic integration | Not implemented; the `alembic` extra only installs Alembic |
| FastAPI dependencies | Not implemented; the `fastapi` extra only installs FastAPI |

## Install

aiospanner needs Python 3.11 or later. It is not on PyPI: install it from a checkout.

```bash
pip install -e path/to/aiospanner
```

Extras: `numpy` to bind numpy arrays as vectors, and `testing` for the pytest plugin.

## Quick start

This example runs against the Spanner emulator, so it needs no Google Cloud project. Start the emulator from the repository root and point the client at it:

```bash
docker compose -f docker/compose.yml up -d
```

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

## Before you write transactional code

Two Spanner behaviors differ from other databases and shape how you use the dialect:

- A SQLAlchemy connection opens a read-write transaction by default, and its reads take locks. Use a read-only connection for work that only reads.
- Spanner aborts read-write transactions to resolve lock conflicts and expects you to run them again. Wrap units of work in `run_transaction`.

[Transactions with SQLAlchemy](docs/transactions.md) covers both.

## Documentation

- [Transactions with SQLAlchemy](docs/transactions.md): read-only and autocommit connections, retries, schema changes, pool size.
- [Data API](docs/data-api.md): queries, mutations, `BatchWrite`, partitioned DML and errors without an ORM.
- [ARCHITECTURE.md](ARCHITECTURE.md): layers, where each thing lives and the invariants.
- [ADR-0001](docs/decisions/0001-architecture.md): why the dialect and the DB-API are our own.
- [ADR-0002](docs/decisions/0002-retry-priority.md): how a retried transaction keeps its lock priority.
- [CONTRIBUTING.md](CONTRIBUTING.md): development setup, tests and conventions.
