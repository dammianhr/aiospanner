---
title: "FastAPI with Cloud Spanner: lifespan, sessions and error handlers"
description: "Use Cloud Spanner in a FastAPI app with aiospanner[fastapi]: one engine in the lifespan, a session or read-only reader per request and errors mapped to HTTP status codes."
---

# FastAPI integration

`aiospanner.fastapi` gives a FastAPI app three things that every app on Spanner needs: a lifespan that opens the engine and the data API, dependencies that give each request a session, and exception handlers that turn database errors into HTTP status codes. It reads no settings, creates no tables and adds no routes or middleware. [Use it in a web app](../tutorial/web-app.md) walks through a complete app, and [ADR-0005](../decisions/0005-fastapi.md) records the design.

## Install { #install }

```bash
pip install "aiospanner[fastapi]"
```

The extra installs `fastapi>=0.162,<1`. Importing `aiospanner.fastapi` without it raises an `ImportError` that names the extra. The rest of aiospanner never imports the package.

## Open the database in the lifespan { #open-the-database-in-the-lifespan }

```python
from fastapi import FastAPI
from aiospanner.fastapi import Session, register_error_handlers, spanner_lifespan

app = FastAPI(lifespan=spanner_lifespan("projects/<p>/instances/<i>/databases/<d>"))
register_error_handlers(app)
```

`spanner_lifespan(path, **options)` opens a `Database`, creates an `AsyncEngine` that uses the backend of that `Database`, and stores a `SpannerResources` on `app.state.spanner`. Both share one Spanner client and one gRPC channel. When the app stops, or when startup fails part way, the engine is disposed first and the database closed after it.

When the app opens other resources too, use `spanner_resources` inside your own lifespan. It is an async context manager and yields the resources:

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from aiospanner.fastapi import spanner_resources


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, object]]:
    async with spanner_resources(app, path, backend="threaded") as resources:
        async with resources.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield {"spanner": resources}
```

Yielding `{"spanner": resources}` is optional: it puts the resources in the lifespan state, which Starlette hands to the routes of a mounted sub-app, whose own `app.state` is empty. `spanner_lifespan` does it for you. Without it, the dependencies work in the app that owns the lifespan but not in a `Mount`.

Both take these keyword arguments:

| Argument | Meaning |
|---|---|
| `backend` | `"native"` (default) or `"threaded"`; see [Backends](backends.md) |
| `dialect` | `"googlesql"` (default) or `"postgresql"`; see [PostgreSQL-dialect databases](postgresql.md) |
| `state_name` | The `app.state` attribute that holds the resources. Default `"spanner"` |
| `database_options` | More options for `Database.from_path`, such as `credentials` or `database_role` |
| `engine_options` | More keyword arguments for `create_async_engine`, such as `pool_size`. `connect_args` is refused: the engine receives the backend of the `Database`, so give Spanner options as `database_options` |
| `session_options` | Keyword arguments for `async_sessionmaker`. `expire_on_commit` is `False` unless you set it, so a route can read an object after committing it |

`SpannerResources` has four attributes: `database` (the data API), `engine`, `sessions` (read-write sessions) and `readers` (read-only sessions, which take no locks; see [Read-only and stale reads](../tutorial/reads.md)).

## Take a session in a route { #take-a-session-in-a-route }

```python
from sqlalchemy import select


@app.get("/health")
async def health(session: Session) -> dict[str, int]:
    return {"select_1": (await session.execute(select(1))).scalar_one()}
```

| Annotation | A route receives |
|---|---|
| `Session` | A read-write `AsyncSession`, closed when the request ends |
| `Reader` | A read-only `AsyncSession` |
| `Spanner` | The `Database` of the data API, for `insert_or_update` and the other mutations |
| `Resources` | The `SpannerResources`, for code that needs a session factory, such as `run_transaction(resources.sessions, unit)` |

Each `Session` opens a read-write transaction, even in a route that only reads, so give those routes a `Reader`. A route that needs the resources before the lifespan has opened them gets a `RuntimeError` that says to open them with `spanner_lifespan` or `spanner_resources`.

## Map errors to status codes { #map-errors-to-status-codes }

`register_error_handlers(app)` registers handlers for `sqlalchemy.exc.DBAPIError`, `aiospanner.Error` and the pool's `sqlalchemy.exc.TimeoutError`:

| Error | Status |
|---|---|
| `IntegrityError` | 409 |
| `DataError` | 422 |
| `OperationalError`, including an abort that outlasted `run_transaction` | 503 with `Retry-After`, from the abort delay |
| A mutation, such as `db.update`, of a row that does not exist | 404 |
| `ProgrammingError` | 500, logged, or 400 with `programming_error_status=400` |
| `ProgrammingError` caused by a missing database or instance or a denied permission, and any other `aiospanner.Error` or `DBAPIError` | 500, logged |
| The pool has no connection free in time | 503 with `Retry-After: 1`, logged |

Spanner reports a mistake in a statement, a table or column that does not exist and a value it rejects in the same way, so the library answers 500 for every `ProgrammingError` by default: a missing table after a deploy that skipped its migration must not look like a client error. If your statements are fixed and only values come from clients, call `register_error_handlers(app, programming_error_status=400)`, as the example does. A missing database or instance and a denied permission stay 500. The 503 of an `OperationalError` is logged at WARNING, and at ERROR when Spanner refused the credentials, which a retry does not fix.

The body is `{"detail": "..."}` with a fixed message, never the one from Spanner, which names tables and columns. The logged cases go to the `aiospanner.fastapi` logger with the traceback. A session raises SQLAlchemy's `DBAPIError` with the aiospanner error in `.orig`, and the data API raises the aiospanner error; both give the same response. See [Errors](errors.md) for the classes.

To change one response, register your own handler for a narrower class after `register_error_handlers`: FastAPI picks the most specific class. To use the mapping elsewhere, `map_database_error(error)` returns a `DatabaseHttpError` with `status_code`, `detail`, `headers` and `log_level`, and `database_error_handler` and `pool_timeout_handler` are the handlers themselves.

## More than one database { #more-than-one-database }

Give each database its own `state_name` and build its dependencies with `spanner_dependencies`. Opening a second set of resources under a name that is already taken raises a `ValueError`.

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from aiospanner.fastapi import spanner_dependencies, spanner_resources

orders = spanner_dependencies("orders")
billing = spanner_dependencies("billing")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with (
        spanner_resources(app, orders_path, state_name="orders"),
        spanner_resources(app, billing_path, state_name="billing"),
    ):
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/totals")
async def totals(
    a: Annotated[AsyncSession, Depends(orders.get_session)],
    b: Annotated[AsyncSession, Depends(billing.get_reader)],
) -> dict[str, int]: ...
```

`Session`, `Reader`, `Spanner` and `Resources` are the dependencies for the default `state_name`.

## Test the app { #test-the-app }

Run the lifespan and call the app in process with `httpx`, as `tests/docs/test_fastapi_example.py` does against the emulator:

```python
import httpx


async def test_health() -> None:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/health")).status_code == 200
```

## What the package does not do { #what-the-package-does-not-do }

- It reads no environment variable. Read your settings and pass them to `spanner_lifespan`.
- It creates no tables. Use Alembic ([Migrations with Alembic](alembic.md)) or `create_all` in your lifespan.
- It adds no routes, middleware or health check. The error bodies carry only `detail`; add a request id with your own middleware if you want to point a client at a log line.
- `InvalidVectorQueryError` is a `ValueError` raised while a vector query is built, so the handlers do not map it. Validate the input of a vector search before you build the query.
- Each ASGI worker process opens its own client, because the resources are created in the lifespan. aiospanner keeps one Spanner client per event loop.
- While the version is `0.x`, the names and the status codes can change between minor releases.
