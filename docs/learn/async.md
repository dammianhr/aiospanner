---
description: "Why async helps with Cloud Spanner, how the native and threaded backends differ, and the rules that follow, such as one client per event loop."
---

# Async and Spanner

This page explains what async code changes when you talk to Spanner, and the few rules that follow from it. You do not need it to run the tutorial, but it answers most "why does it work this way" questions.

## In a hurry? { #in-a-hurry }

- **Your app runs on asyncio** (FastAPI or Starlette with `async def` routes, Litestar, aiohttp, a queue consumer, an `asyncio.run` script): use aiospanner and `await` every database call.
- **Create one engine per process, inside the event loop that uses it**, usually at startup, and `await engine.dispose()` at shutdown. Do not use one engine from two event loops.
- **Use one `AsyncSession` per task.** To run queries at the same time, give each task its own session from an `async_sessionmaker`.
- **Wrap read-write work in `run_transaction`.** More concurrency means more lock conflicts, and Spanner resolves them by aborting transactions.
- **Your app is synchronous** (Flask, Django views without async, a plain script): aiospanner is async only. Call it through `asyncio.run` at the edge of your program, or use a synchronous Spanner library.
- **The default backend misbehaves?** Add `?backend=threaded` to the URL. Nothing else changes.

The rest of the page explains these rules.

## Why async helps with Spanner { #why-async-helps-with-spanner }

Spanner is a database you reach over the network. Every query, commit and schema change is a round trip that takes milliseconds, and most of that time your code only waits.

Synchronous code waits by blocking a thread. To serve 200 requests at once, a synchronous app needs about 200 threads, each holding memory and a stack, and switching between them costs CPU.

Async code waits by giving control back to the event loop. While one request waits for Spanner, the same thread runs the next request, and the one after that. One process serves many concurrent requests with one thread.

```python
async def get_singer(session: AsyncSession, singer_id: uuid.UUID) -> Singer | None:
    return await session.get(Singer, singer_id)  # the loop serves other requests while this waits
```

Async helps when your workload waits on I/O: web APIs, workers that read and write rows, fan-out reads. It does not make a single query faster, and it does not help CPU-heavy work such as computing embeddings. Run that in a process pool, or in a separate service.

## Native and threaded backends { #native-and-threaded-backends }

aiospanner talks to Spanner through a backend. You choose it with the `backend` URL option, and the rest of your code is the same for both.

The `native` backend runs the asyncio client of `google-cloud-spanner`, which Google marks experimental, as coroutines on your event loop. The `threaded` backend runs the stable synchronous client in a bounded thread pool. Neither blocks the event loop. [Backends](../advanced/backends.md#choose-a-backend) compares them.

```python
engine = create_async_engine(f"spanner+aiospanner:///{path}?backend=threaded")
```

Use `native` unless you hit a problem in the asyncio client. Then switch to `threaded` with one URL change, and report the problem. [Backends](../advanced/backends.md) has the details, including how to share one backend between an engine and the data API.

## One client per event loop { #one-client-per-event-loop }

An asyncio client belongs to the event loop it was created in: its gRPC channel and its locks cannot move to another loop. aiospanner therefore keeps one backend per event loop and per database settings, and every connection opened in that loop shares it.

Two things follow:

- **Connections are cheap.** A pooled connection is a small object over the shared client, not a network connection. The pool size of the engine limits how many transactions run at the same time, not how many sockets are open. [Engine and pool options](../advanced/engine-options.md) shows how to size it.
- **An engine stays in one loop.** Create the engine in the loop that will use it and dispose it before that loop ends. Code that calls `asyncio.run()` twice, or runs an event loop per thread, needs one engine per loop.

The usual place to create the engine is the startup hook of your framework. FastAPI and Starlette call it `lifespan`:

```python
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.engine = create_async_engine(url)  # created inside the server's event loop
    yield
    await app.state.engine.dispose()
```

[Use it in a web app](../tutorial/web-app.md) builds a full app on this pattern, and [Use aiospanner in other async applications](../how-to/async-workloads.md) shows it for Starlette, Litestar, aiohttp, queue workers and scripts.

## Run queries at the same time { #run-queries-at-the-same-time }

`await` runs one query after another. To run independent queries at the same time, start them as tasks, each with its own session:

```python
async def count(table: type[Base]) -> int:
    async with read_sessions() as session:
        return await session.scalar(select(func.count()).select_from(table))


singers, albums = await asyncio.gather(count(Singer), count(Album))
```

An `AsyncSession` is not safe to share between tasks that run at the same time; this is a SQLAlchemy rule, not a Spanner one. A session factory per engine and a session per task avoids it.

!!! tip
    Reads that only read belong on a read-only engine: they take no locks, so concurrent tasks do not block each other or your writes. See [Read-only and stale reads](../tutorial/reads.md).

## Concurrency and aborted transactions { #concurrency-and-aborted-transactions }

A read-write transaction in Spanner takes locks on what it reads and writes. When two transactions want the same rows, Spanner aborts one of them and expects you to run it again. The more requests your app serves at once, the more often this happens.

`run_transaction` handles it: it runs your function in a transaction, commits it, and runs it again from the start if Spanner aborts it.

```python
async def add_play(session: AsyncSession) -> None:
    song = await session.get(Song, song_id)
    song.plays += 1


await run_transaction(sessions, add_play)
```

Because the function can run more than once, it must not do anything outside the database, such as sending an email or appending to a list defined outside it. [Transactions and retries](../tutorial/transactions.md) explains the rules.

## Do not block the event loop { #do-not-block-the-event-loop }

An async app is only as concurrent as its slowest blocking call. Inside `async def` code:

- Do not call the synchronous `google-cloud-spanner` client or another synchronous database driver. Use aiospanner, or move the call to a thread with `asyncio.to_thread`.
- Do not run CPU-heavy work, such as computing embeddings, on the loop. Use a process pool or a separate service.
- `aiospanner.testing.create_database` and `drop_database` already run the synchronous admin client in a thread, so they are safe to await.

??? info "Technical details: how SQLAlchemy runs async"
    SQLAlchemy's asyncio extension runs its synchronous core inside a greenlet and switches back to the event loop whenever the driver awaits. That is why `metadata.create_all` and reflection go through `await conn.run_sync(...)`: they are synchronous SQLAlchemy APIs that run inside that bridge. aiospanner's dialect is an asyncio dialect (`is_async = True`) over its own async DB-API, so every database call underneath is a coroutine of the backend.

??? info "Technical details: what is shared, and when it closes"
    Connections with equal settings in the same event loop share one backend, which closes with the last connection. [Run in more than one event loop](../advanced/backends.md#run-in-more-than-one-event-loop) lists what counts as equal settings, and [ADR-0001](../decisions/0001-architecture.md) records the design.

## Recap { #recap }

- Async helps when your code waits on Spanner, which is most of the time in web APIs and workers.
- The `native` backend waits on the event loop; the `threaded` backend uses a bounded thread pool. Switch with `?backend=threaded`.
- Create one engine per process inside the loop that uses it, and dispose it at shutdown.
- Use one session per task, and a read-only engine for reads.
- Wrap read-write work in `run_transaction`, and keep side effects out of it.

Next: start the [Tutorial](../tutorial/index.md).
