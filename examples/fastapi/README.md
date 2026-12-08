# FastAPI example

A small FastAPI app on the aiospanner SQLAlchemy dialect. aiospanner has no FastAPI integration yet, so this shows the plain pattern: one `AsyncEngine` created in the lifespan, one `AsyncSession` per request through a dependency, and `run_transaction` for work that Spanner may abort.

| Route | What it shows |
|---|---|
| `GET /health` | `SELECT 1` through a session |
| `POST /items`, `GET /items/{id}` | ORM insert and lookup of a row with a `Vector(3)` column and a `UUID` key |
| `GET /search?q=1&q=0&q=0&k=2` | nearest neighbors with `cosine_distance` |
| `POST /counters/{name}/incr` | a read-modify-write retried by `run_transaction` when Spanner aborts it |
| `GET /counters/{name}` | read the counter |

## Run it against the emulator

`run.py` creates a database on the emulator, calls every route in process with `httpx`, and does it once for each backend (`native` and `threaded`). It includes 20 concurrent increments of one counter, which must end at exactly 20.

```bash
pip install --pre --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ "aiospanner[fastapi]" httpx
docker compose -f docker/compose.yml up -d
SPANNER_EMULATOR_HOST=localhost:9010 python examples/fastapi/run.py
```

The app is a regular ASGI app. To serve it, create a database and start any ASGI server (for example `uvicorn`, installed separately) on `examples/fastapi/app.py`. It reads these environment variables:

| Variable | Meaning |
|---|---|
| `DATABASE_PATH` | Required. Path of an existing database, `projects/<project>/instances/<instance>/databases/<database>`. |
| `AIOSPANNER_BACKEND` | `native` (default) or `threaded`. |
| `SPANNER_EMULATOR_HOST` | Set it to use the emulator; leave it unset to use Cloud Spanner with Application Default Credentials. |

`run.py` is the path the tests cover.
