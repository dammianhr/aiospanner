---
description: "Create and dispose an aiospanner engine in Starlette, Litestar and aiohttp apps, queue workers, scripts and processes with their own event loops."
---

# Use aiospanner in other async applications

This recipe shows where to create and dispose an engine or a `Database` in asyncio programs other than a FastAPI app: Starlette, Litestar and aiohttp apps, a long-running worker, a script, and processes that each run their own event loop. The tutorial's [web app chapter](../tutorial/web-app.md) covers FastAPI.

## Follow one rule: one engine per event loop { #follow-one-rule-one-engine-per-event-loop }

An engine, a `Database` and the clients behind them belong to the event loop that first uses them. Every pattern on this page applies the same three steps:

1. Create the engine or `Database` inside the running event loop, at startup.
2. Share it across the tasks of that loop; open a session or connection per unit of work.
3. Dispose it in the same loop, at shutdown: `await engine.dispose()`, `await db.close()`.

Never share an engine between threads or between two `asyncio.run()` calls; with the native backend, the second loop fails with `RuntimeError: Event loop is closed`. [Backends](../advanced/backends.md#run-in-more-than-one-event-loop) explains why.

## Starlette { #starlette }

Starlette runs startup and shutdown code in a lifespan context manager. State it yields is available on `request.state`. This is a pattern, not a complete app:

```python
import contextlib
from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


@contextlib.asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[dict[str, object]]:
    engine = create_async_engine(DATABASE_URL)
    try:
        yield {"engine": engine}
    finally:
        await engine.dispose()


async def health(request: Request) -> JSONResponse:
    async with request.state.engine.connect() as conn:
        return JSONResponse({"select_1": await conn.scalar(text("SELECT 1"))})


app = Starlette(routes=[Route("/health", health)], lifespan=lifespan)
```

## Litestar { #litestar }

Litestar takes a list of lifespan context managers that receive the app; store the engine on `app.state`. This is a pattern, not a complete app:

```python
import contextlib
from collections.abc import AsyncIterator

from litestar import Litestar, get
from litestar.datastructures import State
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


@contextlib.asynccontextmanager
async def spanner_engine(app: Litestar) -> AsyncIterator[None]:
    app.state.engine = create_async_engine(DATABASE_URL)
    try:
        yield
    finally:
        await app.state.engine.dispose()


@get("/health")
async def health(state: State) -> dict[str, int]:
    async with state.engine.connect() as conn:
        return {"select_1": await conn.scalar(text("SELECT 1"))}


app = Litestar(route_handlers=[health], lifespan=[spanner_engine])
```

Litestar's `on_startup` and `on_shutdown` hooks work too: create the engine in one and dispose it in the other.

## aiohttp { #aiohttp }

aiohttp runs the code before `yield` of each `cleanup_ctx` entry at startup and the code after it at cleanup. Store the engine under a typed `web.AppKey`. This is a pattern, not a complete app:

```python
import contextlib
from collections.abc import AsyncIterator

from aiohttp import web
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

engine_key = web.AppKey("engine", AsyncEngine)


@contextlib.asynccontextmanager
async def spanner_engine(app: web.Application) -> AsyncIterator[None]:
    app[engine_key] = create_async_engine(DATABASE_URL)
    yield
    await app[engine_key].dispose()


async def health(request: web.Request) -> web.Response:
    async with request.app[engine_key].connect() as conn:
        return web.json_response({"select_1": await conn.scalar(text("SELECT 1"))})


app = web.Application()
app.cleanup_ctx.append(spanner_engine)
app.router.add_get("/health", health)
```

## A worker that consumes a queue { #a-worker-that-consumes-a-queue }

A worker process runs one event loop for its whole life: create the engine when it starts, run a fixed number of consumer tasks in an `asyncio.TaskGroup`, and dispose the engine when it stops. Each consumer holds at most one connection at a time, so a pool as large as the number of consumers never makes one wait:

```python title="docs_src/how_to/worker.py" hl_lines="40-44 48 56-62 68"
--8<-- "how_to/worker.py"
```

It prints `(20, 21000)`.

- The queue is bounded, so a producer that is faster than Spanner waits instead of filling memory.
- `run_transaction` retries a job when Spanner aborts its transaction. A job that fails for another reason is logged, and the consumer moves on; without the `try`, the first failure would cancel every consumer in the `TaskGroup`.
- In a real worker, the producer is a message broker client, and a signal handler puts the stop signals on the queue at shutdown.

## A script or command-line tool { #a-script-or-command-line-tool }

A script runs `asyncio.run()` once. Parse the arguments, then create the engine inside the coroutine that `asyncio.run()` starts, and dispose it in `finally`:

```python title="docs_src/how_to/script.py" hl_lines="29 42 46"
--8<-- "how_to/script.py"
```

`python script.py` prints `['Ella Fitzgerald', 'Nina Simone']`; `python script.py "Billie Holiday"` adds a third singer.

`main` takes the arguments as a parameter instead of reading `sys.argv` itself, so tests can call it with their own.

## Processes that start their own event loop { #processes-that-start-their-own-event-loop }

Each process has its own event loops, and an engine cannot cross a process boundary. Create the engine in the process that uses it, after it starts, never in the parent before forking.

- **A worker process with one long-running loop**, such as a process pool member that runs `asyncio.run(serve())`, follows the worker pattern above: one engine per process.
- **A task runner that calls synchronous functions**, such as a job queue whose tasks are plain functions, cannot keep an engine across `asyncio.run()` calls, because each call creates and closes a new loop. Keep one loop per process with `asyncio.Runner` instead, and create the engine in it:

    ```python
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

    runner = asyncio.Runner()  # one event loop for the life of the process


    async def make_engine() -> AsyncEngine:
        return create_async_engine(DATABASE_URL)


    engine = runner.run(make_engine())


    def handle_order(order_id: str) -> None:  # a plain function the task queue calls
        runner.run(process_order(engine, order_id))
    ```

    Every `runner.run()` call runs on the same loop, so the engine and its pooled connections stay valid between tasks. At process exit, run `runner.run(engine.dispose())` and `runner.close()`.

- **A one-off call** where keeping a loop is not worth it can create and dispose the engine inside the coroutine it passes to `asyncio.run()`, as the script above does. Creating an engine costs a client and a channel, so do not do this per request in a busy process.

## Related { #related }

- [Async and Spanner](../learn/async.md)
- [Backends](../advanced/backends.md)
- [Use it in a web app](../tutorial/web-app.md)
- [Size the connection pool](../advanced/engine-options.md#size-the-connection-pool)
