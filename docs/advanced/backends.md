---
title: "Native async and threaded backends for Cloud Spanner"
description: "aiospanner runs on the asyncio client of google-cloud-spanner by default, with a threaded fallback behind one URL option."
---

# Backends

A backend is the part of aiospanner that calls `google-cloud-spanner`. The SQLAlchemy dialect, the DB-API and the data API all run on one, and both backends give them the same results and the same exceptions. This page shows how to pick a backend, how to share one between an engine and a `Database`, and what happens when your program runs more than one event loop.

## Choose a backend { #choose-a-backend }

| | `NativeBackend` (`"native"`, the default) | `ThreadedBackend` (`"threaded"`) |
|---|---|---|
| Client | The asyncio client of `google-cloud-spanner` (`AsyncClient`), which Google marks experimental | The stable synchronous client (`Client`) |
| How calls run | As coroutines in your event loop | In a thread pool owned by the backend; the event loop never blocks |
| Concurrency limit | None from the backend; the connection pool limits SQLAlchemy | At most `max_workers` client calls at a time; `None` uses `min(32, cpu_count + 4)` |
| Sessions | Managed by the client, multiplexed | Managed by the client, multiplexed |

Use the native backend unless it fails you. The threaded backend exists as a fallback: if an upgrade of `google-cloud-spanner` breaks the experimental asyncio client, switching backends is a configuration change, not a code change. Choosing the threaded backend never imports the asyncio client.

Select the backend where you configure the connection:

```python
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner import Database, dbapi

path = "projects/my-project/instances/my-instance/databases/my-database"

engine = create_async_engine(f"spanner+aiospanner:///{path}?backend=threaded&max_workers=16")
db = Database.from_path(path, backend="threaded", max_workers=16)
conn = await dbapi.connect(path=path, backend="threaded", max_workers=16)
```

`max_workers` must be a positive integer; only the threaded backend uses it. Size it to the number of statements you expect to run at once: a call that finds every worker busy waits for one.

Cancelling a task frees the task, not the worker: the statement it was running finishes in its thread. A rollback of the same transaction returns at once and runs in the thread pool after that statement, so it ends the transaction the statement began; the session goes back to the pool after both. A commit waits for the statement, because it reports the outcome. Closing the backend fails the calls still waiting for a worker with `InterfaceError`.

## Share one client between an engine and a Database { #share-one-client-between-an-engine-and-a-database }

An engine and a `Database` can run on the same backend, and so on the same client, gRPC channel and session. Open the `Database` first and pass its backend in `connect_args`:

```python title="docs_src/advanced/backends_share.py" hl_lines="14-16 35-36"
--8<-- "advanced/backends_share.py"
```

It prints `['Carnegie Hall', 'Royal Albert Hall']`.

The engine never closes a backend it was given: the `Database` owns it. Dispose the engine before the `Database` closes, as the `finally` block does, so no pooled connection outlives the backend.

When the backend comes from `connect_args`, the URL still has to name a valid database, but its query options are not used: the backend is already configured.

To build a backend yourself, use `aiospanner.backends.create_backend(config)` with a [`DatabaseConfig`](../reference/options.md), open it, and wrap it with `Database(backend, owns_backend=False)` so that closing the `Database` leaves the backend open for its other users.

## Run in more than one event loop { #run-in-more-than-one-event-loop }

An asyncio client belongs to the event loop that created it, so aiospanner keeps one backend per event loop:

- Connections opened in the same loop with equal settings share one backend. Settings are equal when the database, backend kind, emulator host, database role, `max_workers`, SQL dialect and `client_options` match and `credentials` is the same object. Two engines with the same URL in one loop therefore share a client.
- The backend closes when its last connection closes, for example when you dispose the last engine that uses it.
- Connections opened in another loop, including a loop in another thread, get their own backend.

Create each engine or `Database` inside the loop that uses it and dispose it before that loop ends. An engine kept across two `asyncio.run()` calls holds pooled connections of the first loop; with the native backend, the second call fails with `RuntimeError: Event loop is closed`. If a loop ends without its connections closing, aiospanner forgets their backend without closing it, and its channel stays open until the garbage collector finds it.

[Use aiospanner in other async applications](../how-to/async-workloads.md) shows where to create and dispose the engine in common frameworks, workers and scripts.

??? info "Technical details"
    The threaded backend reads a streamed query from a worker thread in chunks of 500 rows, so a stream holds no worker thread while your code processes a chunk. Both backends use the client's multiplexed session, so aiospanner has no session pool to size. [ADR-0001](../decisions/0001-architecture.md) records why both backends exist.

## Related { #related }

- [Engine and pool options](engine-options.md)
- [Async and Spanner](../learn/async.md)
- [Backends reference](../reference/backends.md)
- [Use aiospanner in other async applications](../how-to/async-workloads.md)
