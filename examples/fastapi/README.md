# FastAPI example

A FastAPI app on the aiospanner SQLAlchemy dialect and data API. It uses [`aiospanner.fastapi`](https://dammianhr.github.io/aiospanner/advanced/fastapi/) for the lifespan, the session dependencies and the mapping of database errors to HTTP status codes, and adds its own settings, tables and routes: `run_transaction` for work that Spanner may abort, keyset pagination and bulk loading with the data API.

| Route | What it shows |
|---|---|
| `GET /health` | `SELECT 1` through a session |
| `POST /items`, `GET /items/{id}`, `DELETE /items/{id}` | ORM insert, lookup and delete of a row with a `Vector(3)` column and a `UUID` key. A client may send its own `id`, so a repeated request is a 409 instead of a second item |
| `GET /items?limit=20&after=<id>` | keyset pagination over the primary key, without `OFFSET`, on a read-only session |
| `POST /items/batch` | bulk load with the data API (`Database.insert_or_update`) over the same Spanner client as the engine: one atomic commit, safe to repeat because every item carries its own `id` |
| `GET /search?q=1&q=0&q=0&k=2` | nearest neighbors with `cosine_distance` |
| `POST /counters/{name}/incr` | a read-modify-write retried by `run_transaction` when Spanner aborts it |
| `GET /counters/{name}` | read the counter |

## Errors

Exception handlers map the errors of aiospanner to a status code. The handler for database errors treats an error the same whether SQLAlchemy wrapped it (routes that use a session) or not (routes that use the data API), and it never sends Spanner's message, which names tables and columns.

| Error | Status | Example |
|---|---|---|
| `IntegrityError` | 409 | `POST /items` with an `id` that exists |
| a row the route needs does not exist | 404 | `GET /items/{id}` of an id that does not exist |
| `OperationalError`, including an abort that outlasts `run_transaction` | 503 with `Retry-After` | the database is unavailable or the counter is too contended |
| no connection free in the pool (`sqlalchemy.exc.TimeoutError`) | 503 with `Retry-After` | the app is overloaded |
| `DataError` | 422 | `POST /counters/{name}/incr` with a name longer than its `STRING(64)` column |
| `ProgrammingError` | 400, logged | `POST /items` with a float that does not fit `FLOAT32`; the app asks for 400 because its statements are fixed |
| `ProgrammingError` caused by a missing database or a denied permission | 500, logged | the service is misconfigured, not the request |
| any other `aiospanner.Error` | 500, logged | |

FastAPI answers 422 for a body, vector or cursor that does not validate, and the app answers 422 for a `limit` above `APP_PAGE_SIZE_MAX` and 413 when `POST /items/batch` gets more than `APP_BATCH_MAX_ITEMS` items. Put a limit on the request body in the server or the proxy too: the app parses a body before it counts the items.

The counter route leaves the length of `name` to the database on purpose, to show a limit that only the schema enforces. A real app would also validate it with `Path(max_length=64)`.

Only the counter route retries aborts: it runs in `run_transaction`, which runs the whole unit again until it commits or `APP_TRANSACTION_TIMEOUT` seconds pass. The routes that commit once answer 503 on the first abort, and the client retries them. That is safe because a `POST /items` with a client `id` repeats as a 409 and `POST /items/batch` is an upsert.

## Run it against the emulator

`run.py` creates a database on the emulator, calls every route in process with `httpx`, and does it once for each backend (`native` and `threaded`). It includes 20 concurrent increments of one counter, which must end at exactly 20.

```bash
pip install "aiospanner[fastapi]" httpx
docker compose -f docker/compose.yml up -d
SPANNER_EMULATOR_HOST=localhost:9010 python examples/fastapi/run.py
```

## Configuration

The app reads its settings from environment variables when it starts, and refuses to start when one is invalid. `config.py` holds them: a pydantic `Settings` with one field per variable, which `app.py` imports. It needs no package besides the ones FastAPI installs.

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | Required. The URL of an existing GoogleSQL database, `spanner+aiospanner:///projects/<project>/instances/<instance>/databases/<database>`, the same variable as the [Alembic example](../alembic/README.md). The app reads the path and `?backend=native` (default) or `?backend=threaded` from it. |
| `SPANNER_EMULATOR_HOST` | Set it to use the emulator; leave it unset to use Cloud Spanner with Application Default Credentials. |
| `APP_CREATE_SCHEMA` | `true` (default) creates the tables at startup. Use `false` when a migration owns the schema. |
| `APP_PAGE_SIZE_MAX` | Largest page `GET /items` returns, whatever `limit` asks for. Default `100`. |
| `APP_BATCH_MAX_ITEMS` | Most items `POST /items/batch` accepts, up to `20000`, the rows of one commit. Default `1000`. |
| `APP_TRANSACTION_TIMEOUT` | Seconds a write may take: the deadline of `run_transaction` and of the batch commit. Default `30`. |

## Serve it with uvicorn

The app is a regular ASGI app. `run.py` creates a database for you; to serve the app yourself, create one and start [uvicorn](https://www.uvicorn.org/), installed separately, from the root of the repository:

```bash
pip install "aiospanner[fastapi]" uvicorn
export SPANNER_EMULATOR_HOST=localhost:9010
export DATABASE_URL=spanner+aiospanner:///$(python -c 'import asyncio; from aiospanner.testing import create_database; print(asyncio.run(create_database()))')
uvicorn app:app --app-dir examples/fastapi --port 8000
curl localhost:8000/health
```

The server was run this way against the emulator on both backends (`DATABASE_URL="...?backend=threaded"` selects the second): the routes answered and a `SIGTERM` shut the lifespan down cleanly.

`run.py` and `tests/docs/test_fastapi_example.py` are the paths the tests cover: the test calls every route and every error code on both backends.
