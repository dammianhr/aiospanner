# Engine and pool options

This page lists everything you can configure on a `spanner+aiospanner` engine: the URL and its options, `connect_args`, the pool, and the execution options that change how a connection or a statement runs.

## Write the URL

```text
spanner+aiospanner:///projects/<project>/instances/<instance>/databases/<database>?<options>
```

The resource name goes in the path, after three slashes. The URL has no host, user or password: the emulator host comes from `SPANNER_EMULATOR_HOST` and credentials from Application Default Credentials or `connect_args`.

The query string takes these options, and no others:

| Option | Value | Default |
|---|---|---|
| `backend` | `native` or `threaded`; see [Backends](backends.md) | `native` |
| `emulator_host` | `host:port` of the Spanner emulator | `SPANNER_EMULATOR_HOST` |
| `database_role` | A fine-grained access control role; see [Connect to Cloud Spanner](cloud.md) | None |
| `max_workers` | Thread pool size of the threaded backend | `min(32, cpu_count + 4)` |
| `dialect` | `googlesql` or `postgresql`, the dialect of the database; see [PostgreSQL-dialect databases](postgresql.md) | `googlesql` |

`create_async_engine` checks the URL and raises `sqlalchemy.exc.ArgumentError` when it is wrong:

| Message starts with | Fix |
|---|---|
| `the URL needs a database path` | Add `/projects/<p>/instances/<i>/databases/<d>` after `spanner+aiospanner://`. |
| `invalid Spanner database path` | Write all three parts of the resource name. |
| `unknown URL options ['pool']` | Remove the option, or pass it in `connect_args` if it is a `DatabaseConfig` field. |
| `unknown backend 'fast'` | Use `native` or `threaded`. |
| `the URL asks for dialect=` | The engine serves the other dialect; use the matching URL scheme and `dialect` value. |
| `the database is a postgresql database` | Add `?dialect=postgresql` to the URL. The check runs on the first connection. |

## Pass credentials and client options

Credentials never go in the URL or its query string: pass them in `connect_args`. The example acts as a service account through impersonation, without a key file.

`connect_args` takes any field of [`DatabaseConfig`](../reference/options.md) except the path. Values there replace the ones from the URL.

```python
import google.auth
from google.auth import impersonated_credentials

source, _ = google.auth.default()
credentials = impersonated_credentials.Credentials(
    source_credentials=source,
    target_principal="spanner-app@my-project.iam.gserviceaccount.com",
    target_scopes=["https://www.googleapis.com/auth/spanner.data"],
)
engine = create_async_engine(url, connect_args={"credentials": credentials})
```

| Key | Use |
|---|---|
| `credentials` | Explicit `google.auth` credentials instead of Application Default Credentials |
| `client_options` | A mapping of extra keyword arguments for the `google.cloud.spanner_v1.Client` constructor, such as `{"route_to_leader_enabled": False}` |
| `backend` | A backend name, or an open backend to share; see [Share one client between an engine and a Database](backends.md#share-one-client-between-an-engine-and-a-database) |
| `emulator_host`, `database_role`, `max_workers` | As in the URL |

A key that is not a `DatabaseConfig` field fails at the first connection with `sqlalchemy.exc.InterfaceError: invalid connection option`.

## Size the connection pool

A pooled connection is a small object, not a network connection: every connection of an engine shares one Spanner client and its gRPC channel. The pool still limits how many transactions run at once. The SQLAlchemy defaults allow 15 (`pool_size=5` plus `max_overflow=10`), and a checkout that finds the pool empty waits up to 30 seconds (`pool_timeout`) and then fails with `sqlalchemy.exc.TimeoutError`.

Raise the limits to the concurrency you expect:

```python
engine = create_async_engine(url, pool_size=20, max_overflow=80)
```

Leave `pool_pre_ping` off. It adds a round trip before each checkout and cannot find a broken connection, because there is none to break: Spanner errors never invalidate a pooled connection.

With the threaded backend, `max_workers` is a second limit: a statement waits for a free worker thread even when the pool has a connection for it.

## Set execution options

Execution options change how a connection or a statement runs. Set connection options on the engine, to derive an engine that shares the pool, or on a connection before its transaction begins:

```python
reads = engine.execution_options(read_only=True)

async with engine.connect() as conn:
    await conn.execution_options(request_priority="low")
```

Connection options are reset when the connection returns to the pool, so they never leak into the next checkout.

| Option | Level | Value | Effect |
|---|---|---|---|
| `isolation_level` | Connection | `"SERIALIZABLE"` (default), `"REPEATABLE READ"`, `"AUTOCOMMIT"` | See [Isolation, autocommit and partitioned DML](isolation.md) |
| `read_only` | Connection | `True` or `False` | Run transactions as read-only snapshots without locks; DML and DDL raise `ProgrammingError` |
| `staleness` | Connection | A `ReadOptions` or a dict with one of `exact_staleness`, `read_timestamp`, `max_staleness`, `min_read_timestamp` | Read at an earlier timestamp, on read-only and `AUTOCOMMIT` connections only (a read-write connection ignores it); `max_staleness` and `min_read_timestamp` only with `AUTOCOMMIT` |
| `request_priority` | Connection | `"low"`, `"medium"`, `"high"` | Priority of the statements and commits of the connection; see [Request priority and tags](request-options.md) |
| `transaction_tag` | Connection | A string | Tag of its read-write transactions |
| `retry_of` | Connection | The `transaction_id` of an aborted transaction | The next read-write transaction retries it and gets a higher lock priority; `run_transaction` sets it for you |
| `autocommit_dml_mode` | Connection | `"transactional"` (default) or `"partitioned_non_atomic"` | How DML runs under `AUTOCOMMIT` |
| `request_tag` | Statement | A string | Tag of one statement |
| `single_use_read` | Statement | `True` | Run a query in its own strong read-only transaction, even inside a read-write transaction |

Set statement options on the statement:

```python
from sqlalchemy import func, select

count = select(func.count()).select_from(Singer)
await conn.execute(count.execution_options(request_tag="report=totals"))
```

`read_only=True` catches code that writes by mistake, but it is not access control: the same credentials can still write through another connection. To stop an application from writing, grant it only read permissions in IAM, or use a `database_role`; see [Connect to Cloud Spanner](cloud.md#use-a-database-role).

Set `read_only`, `staleness` and `isolation_level` before a transaction begins on the connection: changing them while one is open raises an error.

`single_use_read` reads committed data without the locks of the surrounding transaction, and does not see that transaction's uncommitted writes. Reflection uses it, because Spanner rejects `INFORMATION_SCHEMA` queries in read-write transactions.

## Name bound parameters

GoogleSQL parameter names hold only ASCII letters, digits and underscores, so the dialect renders a column key or `bindparam()` name such as `"my-col"` as `@my_col`: any other character becomes `_`, and a leading digit gets a `_` before it. The keys you pass in Python do not change. When two names end up alike, SQLAlchemy appends `__<n>` to one of them.

Two cases need names made of letters, digits and underscores only:

- A bound parameter outside `VALUES` in a multi-row `INSERT`, such as one in `RETURNING`. Its escaped name can end up as `<column key>__<n>`, the name SQLAlchemy gives to row `n` of that column, and SQLAlchemy would overwrite its value with the row's. The dialect raises `CompileError` instead.
- A `bindparam(..., literal_execute=True)`: SQLAlchemy fails with `KeyError` when its name needs escaping.
