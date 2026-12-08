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
pip install "aiospanner[fastapi]" httpx
docker compose -f docker/compose.yml up -d
SPANNER_EMULATOR_HOST=localhost:9010 python examples/fastapi/run.py
```

The app is a regular ASGI app. To serve it, create a database, set `DATABASE_PATH` to its path and start any ASGI server on `examples/fastapi/app.py`. Set `SPANNER_EMULATOR_HOST` to use the emulator, or leave it unset to use Cloud Spanner with Application Default Credentials. `run.py` is the tested path; serving with a server has not been tried.
