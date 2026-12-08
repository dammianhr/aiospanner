# Use it in a web app

This page walks through a small FastAPI app on the aiospanner SQLAlchemy dialect: one engine for the app, one session per request, a counter that survives aborts and a vector search route. The app is the tested example in [`examples/fastapi`](https://github.com/dammianhr/aiospanner/tree/main/examples/fastapi):

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py"
```

aiospanner has no FastAPI integration: no dependencies, no settings classes, no middleware. The app uses the plain FastAPI pattern of a lifespan and a dependency, and you can use the same pattern with Starlette, Litestar or any other ASGI framework; [Other async frameworks and workers](../how-to/async-workloads.md) covers them. The `fastapi` extra of aiospanner only installs FastAPI and `pydantic-settings`.

## Run it

`examples/fastapi/run.py` creates a database on the emulator, calls every route in process with `httpx`, and does it once for each backend. It includes 20 concurrent increments of one counter, which must end at exactly 20. From a checkout, with the emulator running as in [First steps](first-steps.md):

```bash
pip install --pre --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ "aiospanner[fastapi]" httpx
SPANNER_EMULATOR_HOST=localhost:9010 python examples/fastapi/run.py
```

```text

=== backend: native ===
GET /health -> 200 {'select_1': 1}
POST /items north -> 201
POST /items east -> 201
POST /items up -> 201
GET /items/{id} -> 200 east [0.0, 1.0, 0.0]
GET /items/<missing> -> 404 {'detail': 'item not found'}
GET /search?q=1,0,0 -> 200 [{'name': 'north', 'distance': 0.0}, {'name': 'up', 'distance': 0.0061}]
20 concurrent POST /counters/hits/incr -> GET /counters/hits -> {'value': 20}

=== backend: threaded ===
GET /health -> 200 {'select_1': 1}
POST /items north -> 201
POST /items east -> 201
POST /items up -> 201
GET /items/{id} -> 200 east [0.0, 1.0, 0.0]
GET /items/<missing> -> 404 {'detail': 'item not found'}
GET /search?q=1,0,0 -> 200 [{'name': 'north', 'distance': 0.0}, {'name': 'up', 'distance': 0.0061}]
20 concurrent POST /counters/hits/incr -> GET /counters/hits -> {'value': 20}

all examples ok
```

`run.py` makes its own throwaway database, so it does not need `DATABASE_URL` or the tutorial database.

To serve the app with an ASGI server instead, set `DATABASE_PATH` to the path of an existing database, such as `projects/aiospanner-test/instances/aiospanner-test/databases/tutorial`, and start the server on `examples/fastapi/app.py`.

## Create the engine in the lifespan

```python title="examples/fastapi/app.py" hl_lines="4-8 12 15"
--8<-- "examples/fastapi/app.py:52:66"
```

The lifespan runs once when the app starts and once when it stops:

- It creates one `AsyncEngine` for the whole app. An engine holds the Spanner client and the connection pool; creating one per request would open a new client every time.
- It creates the tables with `create_all`, which skips the ones that exist. In production, create the schema before you deploy instead, so that several instances of the app do not race to change it.
- It disposes the engine when the app stops, which closes the Spanner client.

Creating the engine in the lifespan keeps its whole life on the server's event loop. aiospanner keeps one Spanner client per event loop, and an asyncio client cannot move between loops.

## Keep a session factory on the app

```python title="examples/fastapi/app.py" hl_lines="9-10"
--8<-- "examples/fastapi/app.py:52:66"
```

`app.state.sessions` is an `async_sessionmaker` with `expire_on_commit=False`, so routes can read the attributes of an object after committing it. The counter route passes it to `run_transaction`.

## Give each request a session

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py:69:74"
```

`get_session` is a dependency that opens a session for the request and closes it when the request is done. `Session` is an `Annotated` alias, so a route declares `session: Session` to receive one.

## Write the routes

```python title="examples/fastapi/app.py"
--8<-- "examples/fastapi/app.py:77:95"
```

The routes use the session as in [Insert and query](crud.md): `session.add()` and `session.commit()` to create an item with a UUID key, `session.get()` to read one by key, and an `HTTPException` with 404 when it does not exist.

Each session opens a read-write transaction, even in the routes that only read. For a read-heavy app, add a second factory bound to `engine.execution_options(read_only=True)` and a second dependency for routes that only read; see [Read-only and stale reads](reads.md).

## Retry read-modify-write work

```python title="examples/fastapi/app.py" hl_lines="5-12 14"
--8<-- "examples/fastapi/app.py:109:122"
```

The counter reads its value and writes it back. When requests increment the same counter concurrently, Spanner aborts some of their transactions, so the route does not use the request session: it passes a unit of work to `run_transaction` with the session factory, which runs it again on each abort. Twenty concurrent increments end at exactly 20. [Transactions and retries](transactions.md) explains the rules for the unit of work.

## Search by vector

```python title="examples/fastapi/app.py" hl_lines="4-5 7-8"
--8<-- "examples/fastapi/app.py:98:106"
```

`/search` takes the query vector as three repeated `q` parameters, such as `/search?q=1&q=0&q=0&k=2`. `Query(min_length=3, max_length=3)` makes FastAPI reject a vector of another length with a 422 response before it reaches the database, and `Query(ge=1, le=100)` does the same for a `k` outside 1 to 100. The query is the KNN search from [Vector search](vector-search.md); `embedding` is not nullable here, so there is no `NULL` filter.

## Recap

- aiospanner has no FastAPI integration; use the lifespan and dependency pattern, which works for any ASGI framework.
- Create one engine in the lifespan and dispose it on shutdown.
- Give each request its own session through a dependency.
- Wrap read-modify-write work in `run_transaction` with the session factory.

Next: [Test with the emulator](testing.md).
