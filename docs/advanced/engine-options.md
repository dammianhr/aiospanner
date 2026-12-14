---
description: "Configure a spanner+aiospanner engine: the URL, credentials and client options, the connection pool, execution options and bound parameter names."
---

# Engine and pool options

This page lists everything you can configure on a `spanner+aiospanner` engine: the URL and its options, `connect_args`, the pool, and the execution options that change how a connection or a statement runs.

## Write the URL { #write-the-url }

```text
spanner+aiospanner:///projects/<project>/instances/<instance>/databases/<database>?<options>
```

The resource name goes in the path, after three slashes. The URL has no host, user or password: the emulator host comes from `SPANNER_EMULATOR_HOST` and credentials from Application Default Credentials or `connect_args`.

The query string takes `backend`, `dialect`, `emulator_host`, `database_role` and `max_workers`, and no others. [Configuration and execution options](../reference/configuration.md#connection-settings) lists their values and defaults.

`create_async_engine` checks the URL and raises `sqlalchemy.exc.ArgumentError` when it is wrong:

| Message starts with | Fix |
|---|---|
| `the URL needs a database path` | Add `/projects/<p>/instances/<i>/databases/<d>` after `spanner+aiospanner://`. |
| `invalid Spanner database path` | Write all three parts of the resource name. |
| `unknown URL options ['pool']` | Remove the option, or pass it in `connect_args` if it is a `DatabaseConfig` field. |
| `unknown backend 'fast'` | Use `native` or `threaded`. |
| `the URL asks for dialect=` | The engine serves the other dialect; use the matching URL scheme and `dialect` value. |
| `the database is a postgresql database` | Add `?dialect=postgresql` to the URL. The check runs on the first connection. |

## Pass credentials and client options { #pass-credentials-and-client-options }

Credentials never go in the URL or its query string: pass them in `connect_args`, for example `create_async_engine(url, connect_args={"credentials": credentials})`. [Connect to Cloud Spanner](cloud.md#authenticate) shows how to build the credentials, including impersonation.

`connect_args` takes any field of [`DatabaseConfig`](../reference/options.md) except the path. Values there replace the ones from the URL.

The keys are the settings of [Configuration and execution options](../reference/configuration.md#connection-settings). Two of them have no URL form: `credentials`, explicit `google.auth` credentials instead of Application Default Credentials, and `client_options`, a mapping of extra keyword arguments for the `google.cloud.spanner_v1.Client` constructor, such as `{"route_to_leader_enabled": False}`. `backend` also takes an open backend to share; see [Share one client between an engine and a Database](backends.md#share-one-client-between-an-engine-and-a-database).

A key that is not a `DatabaseConfig` field fails at the first connection with `sqlalchemy.exc.InterfaceError: invalid connection option`.

## Size the connection pool { #size-the-connection-pool }

A pooled connection is a small object, not a network connection: every connection of an engine shares one Spanner client and its gRPC channel. The pool still limits how many transactions run at once. The SQLAlchemy defaults allow 15 (`pool_size=5` plus `max_overflow=10`), and a checkout that finds the pool empty waits up to 30 seconds (`pool_timeout`) and then fails with `sqlalchemy.exc.TimeoutError`.

Raise the limits to the concurrency you expect:

```python
engine = create_async_engine(url, pool_size=20, max_overflow=80)
```

Leave `pool_pre_ping` off. It adds a round trip before each checkout and cannot find a broken connection, because there is none to break: Spanner errors never invalidate a pooled connection.

With the threaded backend, `max_workers` is a second limit: a statement waits for a free worker thread even when the pool has a connection for it.

## Set execution options { #set-execution-options }

Execution options change how a connection or a statement runs. Set connection options on the engine, to derive an engine that shares the pool, or on a connection before its transaction begins:

```python
reads = engine.execution_options(read_only=True)

async with engine.connect() as conn:
    await conn.execution_options(request_priority="low")
```

Connection options are reset when the connection returns to the pool, so they never leak into the next checkout.

[Configuration and execution options](../reference/configuration.md#execution-options) lists every option with its values: `isolation_level`, `read_only`, `staleness`, `request_priority`, `transaction_tag`, `retry_of`, `replay_commit` and `autocommit_dml_mode` on a connection, and `request_tag` and `single_use_read` on a statement.

Set statement options on the statement:

```python
from sqlalchemy import func, select

count = select(func.count()).select_from(Singer)
await conn.execute(count.execution_options(request_tag="report=totals"))
```

`read_only=True` catches code that writes by mistake; it is not [access control](../security.md#access-control).

Set `read_only`, `staleness` and `isolation_level` before a transaction begins on the connection: changing them while one is open raises an error.

`single_use_read` reads committed data without the locks of the surrounding transaction, and does not see that transaction's uncommitted writes. Reflection uses it, because Spanner rejects `INFORMATION_SCHEMA` queries in read-write transactions.

## Name bound parameters { #name-bound-parameters }

GoogleSQL parameter names hold only ASCII letters, digits and underscores, so the dialect renders a column key or `bindparam()` name such as `"my-col"` as `@my_col`: any other character becomes `_`, and a leading digit gets a `_` before it. The keys you pass in Python do not change. When two names end up alike, SQLAlchemy appends `__<n>` to one of them.

Two cases need names made of letters, digits and underscores only:

- A bound parameter outside `VALUES` in a multi-row `INSERT`, such as one in `RETURNING`. Its escaped name can end up as `<column key>__<n>`, the name SQLAlchemy gives to row `n` of that column, and SQLAlchemy would overwrite its value with the row's. The dialect raises `CompileError` instead.
- A `bindparam(..., literal_execute=True)`: SQLAlchemy fails with `KeyError` when its name needs escaping.

## Related { #related }

- [Configuration and execution options](../reference/configuration.md)
- [Connect to Cloud Spanner](cloud.md)
- [Backends](backends.md)
- [Isolation, autocommit and partitioned DML](isolation.md)
