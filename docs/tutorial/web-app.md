---
description: "Build a small FastAPI app on Cloud Spanner: one engine, one session per request, retries, error handling, keyset pagination and vector search."
---

# Use it in a web app

This page walks through a small FastAPI app on the aiospanner SQLAlchemy dialect: one engine for the app, one session per request, a counter that survives aborts, error handling, keyset pagination, bulk loading and a vector search route. The app is the tested example in [`examples/fastapi`](https://github.com/dammianhr/aiospanner/tree/main/examples/fastapi):

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py"
```

The app uses [`aiospanner.fastapi`](../advanced/fastapi.md) for the parts every FastAPI app needs: the lifespan, the session dependencies and the error handlers. It adds its own settings, tables and routes. For Starlette, Litestar or another ASGI framework, [Use aiospanner in other async applications](../how-to/async-workloads.md) shows the same pattern without the package. The `fastapi` extra installs FastAPI, which `aiospanner.fastapi` needs.

## Run it { #run-it }

`examples/fastapi/run.py` creates a database on the emulator, calls every route in process with `httpx`, and does it once for each backend. It also calls the error paths and includes 20 concurrent increments of one counter, which must end at exactly 20. From a checkout, with the emulator running as in [First steps](first-steps.md):

```bash
pip install "aiospanner[fastapi]" httpx
SPANNER_EMULATOR_HOST=localhost:9010 python examples/fastapi/run.py
```

```text
=== backend: native ===
GET /health -> 200 {'select_1': 1}
POST /items north -> 201
POST /items east -> 201
POST /items up -> 201
GET /items/{id} -> 200 east [0.0, 1.0, 0.0]
GET /items/<missing> -> 404 {'detail': 'not found'}
GET /search?q=1,0,0 -> 200 [{'name': 'north', 'distance': 0.0}, {'name': 'up', 'distance': 0.0061}]
POST /items/batch (5 items) -> 201 {'rows': 5, 'commits': 1}
POST /items/batch (same 5 again) -> 201 {'rows': 5, 'commits': 1}
GET /items?limit=3, page by page -> 8 items
POST /items (repeated id) -> 409 {'detail': 'the request conflicts with the data or its constraints'}
POST /items (value out of range) -> 400 {'detail': 'the database rejected a value in the request'}
POST /counters/<name too long>/incr -> 422 {'detail': 'a value is out of range for its column'}
DELETE /items/{id} -> 204
DELETE /items/{id} again -> 404 {'detail': 'not found'}
20 concurrent POST /counters/hits/incr -> GET /counters/hits -> {'value': 20}

=== backend: threaded ===
GET /health -> 200 {'select_1': 1}
POST /items north -> 201
POST /items east -> 201
POST /items up -> 201
GET /items/{id} -> 200 east [0.0, 1.0, 0.0]
GET /items/<missing> -> 404 {'detail': 'not found'}
GET /search?q=1,0,0 -> 200 [{'name': 'north', 'distance': 0.0}, {'name': 'up', 'distance': 0.0061}]
POST /items/batch (5 items) -> 201 {'rows': 5, 'commits': 1}
POST /items/batch (same 5 again) -> 201 {'rows': 5, 'commits': 1}
GET /items?limit=3, page by page -> 8 items
POST /items (repeated id) -> 409 {'detail': 'the request conflicts with the data or its constraints'}
POST /items (value out of range) -> 400 {'detail': 'the database rejected a value in the request'}
POST /counters/<name too long>/incr -> 422 {'detail': 'a value is out of range for its column'}
DELETE /items/{id} -> 204
DELETE /items/{id} again -> 404 {'detail': 'not found'}
20 concurrent POST /counters/hits/incr -> GET /counters/hits -> {'value': 20}

all examples ok
```

`run.py` makes its own throwaway database, so it does not need `DATABASE_URL` or the tutorial database.

To serve the app with an ASGI server instead, set `DATABASE_URL` to the URL of an existing database, such as `spanner+aiospanner:///projects/aiospanner-test/instances/aiospanner-test/databases/tutorial`, and start the server on `examples/fastapi/app.py`.

## Read the settings from the environment { #read-the-settings-from-the-environment }

```python title="examples/fastapi/config.py"
--8<-- "examples/fastapi/config.py"
```

`app.py` imports `Settings` from `config.py`. `Settings.from_env()` reads the environment once, when the app starts, and raises pydantic's `ValidationError`, a `ValueError`, for a missing `DATABASE_URL` or an invalid value, so a mistake stops the deploy instead of failing the first request. Each field names its variable in `validation_alias`, which is why the error names it too. The [example's README](https://github.com/dammianhr/aiospanner/tree/main/examples/fastapi) lists every variable.

## Create the engine in the lifespan { #create-the-engine-in-the-lifespan }

```python title="examples/fastapi/app.py" hl_lines="5-7 8-10"
--8<-- "examples/fastapi/app.py:lifespan"
```

The lifespan runs once when the app starts and once when it stops. The app's own lifespan wraps `spanner_resources`, which:

- Opens one `Database`, the data API, and creates one `AsyncEngine` that uses the backend of that `Database`. Both share one Spanner client and one gRPC channel; see [Backends](../advanced/backends.md). An engine holds the Spanner client and the connection pool, so creating one per request would open a new client every time. Both close when the app stops, or when startup fails part way.
- Keeps two session factories: `sessions` for work that writes, with `expire_on_commit=False` so routes can read the attributes of an object after committing it, and `readers`, bound to a copy of the engine with `read_only=True`, for routes that only read; see [Read-only and stale reads](reads.md). The counter route passes `sessions` to `run_transaction`.
- Disposes the engine and closes the `Database` when the app stops, which closes the Spanner client.

The app's part is what the package leaves out: it reads its settings, and it creates the tables with `create_all`, which skips the ones that exist, unless `APP_CREATE_SCHEMA` is `false`. In production, create the schema before you deploy instead, so that several instances of the app do not race to change it.

Creating the engine in the lifespan keeps its whole life on the server's event loop. aiospanner keeps one Spanner client per event loop, and an asyncio client cannot move between loops.

## Give each request a session { #give-each-request-a-session }

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py:imports"
```

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py:dependencies"
```

`Session`, `Reader`, `Spanner` and `Resources` come from `aiospanner.fastapi`. They are `Annotated` aliases of dependencies, so a route declares `session: Session` to receive a session that the dependency opens for the request and closes when the request is done. `Reader` is a read-only session, `Spanner` the `Database` of the data API and `Resources` everything the lifespan opened. Each `Session` opens a read-write transaction, even in the routes that only read, which is why `GET /items` and `GET /search` take a `Reader`. The app adds only its own dependency, `Config`, for its settings.

## Write the routes { #write-the-routes }

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py:routes"
```

The routes use the session as in [Insert and query](crud.md): `session.add()` and `session.commit()` to create an item with a UUID key. The client may send its own `id`, so retrying a `POST` that timed out cannot create a second item: the repeat is a conflict.

## Map database errors to status codes { #map-database-errors-to-status-codes }

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py:errors"
```

Routes do not catch database errors. `register_error_handlers(app)` turns them into responses, so every route answers the same way. The app adds a handler of its own for `NotFound`, which `found()` raises for a row that does not exist:

| Error | Status |
|---|---|
| `IntegrityError`: a repeated key, a foreign key or a check constraint | 409 |
| `NotFound`, raised by `found()` when a row does not exist (the app's own handler) | 404 |
| `OperationalError`: Spanner unavailable, or an abort that outlasted `run_transaction` | 503 with `Retry-After` |
| `sqlalchemy.exc.TimeoutError`: no connection came free in the pool | 503 with `Retry-After` |
| `DataError`: a value does not fit its column | 422 |
| `ProgrammingError`: Spanner rejected a value | 400, logged (the app's choice; the default is 500) |
| A mutation of a row that does not exist | 404 |
| `ProgrammingError` caused by a missing database or a denied permission, or any other `aiospanner.Error` | 500, logged |

A route that uses a session sees SQLAlchemy's wrapper, `DBAPIError`, with the aiospanner error in `.orig`; a route that uses the data API sees the aiospanner error itself. The handlers are registered for both and look at the cause. See [Errors](../advanced/errors.md) for the classes.

The response carries a fixed message and never the one from Spanner, which names tables and columns. Spanner reports a mistake in a statement, a missing table or column and a value it rejects, such as a float outside the range of a `FLOAT32` vector, the same way, as a `ProgrammingError`. The package cannot tell them apart, so it answers 500 by default. This app's statements are fixed and only the values come from the client, so it passes `programming_error_status=400` to `register_error_handlers`. When the client exception behind the error says that the database or instance is missing, or that a permission is denied, the fault is the service's and the answer stays 500. Both are logged with the traceback.

The limits of the schema are enforced by the database, so the handlers are the one place that reports them. The counter route does not check the length of `name`, to show that: a name longer than its `STRING(64)` column fails in Spanner and answers 422. A real app would validate it as well, for example with `Path(max_length=64)`.

Only the counter route retries aborts, inside `run_transaction`. A route that commits once answers 503 on the first abort, and the client tries again. That is safe here because the routes are built for it: a `POST /items` with a client `id` repeats as a 409 instead of a second row, and the batch route upserts.

## Page with a keyset { #page-with-a-keyset }

```python title="examples/fastapi/app.py" hl_lines="13-19"
--8<-- "examples/fastapi/app.py:keyset"
```

`GET /items` returns a page and `next_after`, the id of its last item. The client passes it as `after` to get the next page, and a `null` `next_after` means it read the last one. The query is `WHERE id > :after ORDER BY id LIMIT n`, so Spanner reads from the key where the previous page ended. `OFFSET` makes Spanner read and discard every earlier row, so a deep page gets slower and costs more, and rows written between two requests shift the pages. The query asks for one row more than the page to know whether there is a next one. A `limit` above `APP_PAGE_SIZE_MAX` is a 422, not a silent cut.

Keyset order is the order of the column you page by. A UUID key gives a stable order that is not meaningful; to list by another column, page by that column and the key together, and back the query with an index on them.

## Load rows in bulk with the data API { #load-rows-in-bulk-with-the-data-api }

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py:batch"
```

`POST /items/batch` writes many rows with `Database.insert_or_update`, which sends mutations instead of one DML statement per row; see [Bulk writes with the data API](data-api.md). The `Database` is the one the lifespan opened, so the writes use the same client as the engine.

The route is built so that a client can repeat it:

- **Every item carries its `id`.** A request that timed out, or that got a 503, may or may not have committed. With `insert_or_update`, sending it again sets the same rows to the same values instead of failing or adding a second copy.
- **The write is atomic** (`atomic=True`): one commit, all or nothing. `APP_BATCH_MAX_ITEMS` is at most 20,000, the rows that fit in one commit of three columns. For more rows, let the data API split them into commits, and give every row a stable key so that the client can resume.
- **The request has a deadline**, `APP_TRANSACTION_TIMEOUT`, set with `TransactionOptions(timeout=...)`.

The route answers 413 above `APP_BATCH_MAX_ITEMS`. Limit the size of the body in the server or the proxy as well, because the app parses a body before it counts the items.

## Retry read-modify-write work { #retry-read-modify-write-work }

```python title="examples/fastapi/app.py" hl_lines="5-12 14"
--8<-- "examples/fastapi/app.py:counter"
```

The counter reads its value and writes it back. When requests increment the same counter concurrently, Spanner aborts some of their transactions, so the route does not use the request session: it passes a unit of work to `run_transaction` with the session factory, which runs it again on each abort, until it commits or `APP_TRANSACTION_TIMEOUT` passes. Twenty concurrent increments end at exactly 20. [Transactions and retries](transactions.md) explains the rules for the unit of work.

## Search by vector { #search-by-vector }

```python title="examples/fastapi/app.py" hl_lines="4-5 7-8"
--8<-- "examples/fastapi/app.py:search"
```

`/search` takes the query vector as three repeated `q` parameters, such as `/search?q=1&q=0&q=0&k=2`. `Query(min_length=3, max_length=3)` makes FastAPI reject a vector of another length with a 422 response before it reaches the database, and `Query(ge=1, le=100)` does the same for a `k` outside 1 to 100. The query is the KNN search from [Vector search](vector-search.md); `embedding` is not nullable here, so there is no `NULL` filter.

## Recap { #recap }

- `aiospanner.fastapi` opens the engine and a `Database` over one client in the lifespan, and closes both on shutdown.
- Give each request its own session through `Session`, and a read-only one through `Reader`, to routes that only read.
- `register_error_handlers(app)` maps `IntegrityError`, `OperationalError`, `DataError` and `ProgrammingError` to status codes and sends a fixed message.
- The pattern works for any ASGI framework without the package; see the how-to for Starlette and Litestar.
- Page with a keyset, not `OFFSET`.
- Wrap read-modify-write work in `run_transaction` with the session factory.

Next: [Test with the emulator](testing.md).
