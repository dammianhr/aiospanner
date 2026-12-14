---
description: "Every aiospanner connection setting, pool option and execution option with its name, values and default, in one place to look up."
---

# Configuration and execution options

Every setting of a connection and every execution option, in one place. Use it to look up a name, a value or a default. To learn how to write a URL, size the pool or pass credentials, read [Engine and pool options](../advanced/engine-options.md).

## Connection settings { #connection-settings }

Four entry points open a database, and they take the same settings, the fields of [`DatabaseConfig`](options.md):

- **The URL of a SQLAlchemy engine**, as query options: `spanner+aiospanner:///projects/p/instances/i/databases/d?backend=threaded`.
- **`connect_args`** of `create_async_engine`.
- **`Database.from_path(path, **options)`**, the data API.
- **`aiospanner.dbapi.connect(path=..., **options)`**, the DB-API.

| Setting | Value | Default | In the URL |
|---|---|---|---|
| `backend` | `"native"` or `"threaded"`; see [Backends](../advanced/backends.md). `connect_args` and `dbapi.connect` also take an open backend to share; `Database.from_path` takes only the name | `"native"` | Yes |
| `dialect` | `"googlesql"` or `"postgresql"`, the dialect of the database; see [PostgreSQL-dialect databases](../advanced/postgresql.md) | `"googlesql"` | Yes |
| `emulator_host` | `host:port` of the Spanner emulator | The `SPANNER_EMULATOR_HOST` environment variable | Yes |
| `database_role` | A fine-grained access control role; see [Connect to Cloud Spanner](../advanced/cloud.md) | None | Yes |
| `max_workers` | Size of the thread pool of the threaded backend | `min(32, cpu_count + 4)` | Yes |
| `credentials` | Explicit `google.auth` credentials | Application Default Credentials, or anonymous credentials for the emulator | No |
| `client_options` | A mapping of extra keyword arguments for the constructor of the Spanner client (`Client`, or `AsyncClient` on the native backend) | `{}` | No |

Credentials and client options never go in the URL, because they can hold a secret.

What happens when a setting is wrong:

| Where | Wrong setting | Result |
|---|---|---|
| URL | An option that is not in the table | `sqlalchemy.exc.ArgumentError` when you create the engine |
| `connect_args` | A key that is not a `DatabaseConfig` field | `sqlalchemy.exc.InterfaceError: invalid connection option` at the first connection |
| `Database.from_path` | An option that is not a `DatabaseConfig` field | `TypeError` |
| `connect_args`, `Database.from_path`, `dbapi.connect` | A malformed path or an unknown backend | `ConfigurationError`, before anything connects |

`emulator_host` cannot override the `SPANNER_EMULATOR_HOST` environment variable, because `google-cloud-spanner` reads that variable itself. Opening a backend raises `ConfigurationError` when the variable is set and `emulator_host` is not, or when they differ. Unset the variable to reach Cloud Spanner or a different emulator.

## Pool options { #pool-options }

The pool is SQLAlchemy's, and its options go to `create_async_engine`. A pooled connection is a small object that shares one Spanner client, so the pool limits concurrency and not network connections.

| Option | Default | Effect |
|---|---|---|
| `pool_size` | 5 | Connections kept open |
| `max_overflow` | 10 | Connections above `pool_size` that a burst may open |
| `pool_timeout` | 30 | Seconds a checkout waits for a free connection before `sqlalchemy.exc.TimeoutError` |
| `pool_pre_ping` | Off | Leave it off: it adds a round trip and cannot find a broken connection |

## Execution options { #execution-options }

Execution options change how a connection or a statement runs. Set connection options with `engine.execution_options(...)` or `await conn.execution_options(...)` before a transaction begins. Set statement options with `statement.execution_options(...)`.

| Option | Level | Value | Effect |
|---|---|---|---|
| `isolation_level` | Connection | `"SERIALIZABLE"` (default), `"REPEATABLE READ"`, `"AUTOCOMMIT"` | See [Isolation, autocommit and partitioned DML](../advanced/isolation.md) |
| `read_only` | Connection | `True` or `False` | Run transactions as read-only snapshots without locks; DML and DDL raise `ProgrammingError` |
| `staleness` | Connection | A `ReadOptions` or a dict with one of `exact_staleness`, `read_timestamp`, `max_staleness`, `min_read_timestamp` | Read at an earlier timestamp, on read-only and `AUTOCOMMIT` connections only (a read-write connection ignores it); `max_staleness` and `min_read_timestamp` only with `AUTOCOMMIT` |
| `request_priority` | Connection | `"low"`, `"medium"`, `"high"` | Priority of the statements and commits of the connection; see [Request priority and tags](../advanced/request-options.md) |
| `transaction_tag` | Connection | A string | Tag of its read-write transactions |
| `retry_of` | Connection | The `transaction_id` of an aborted transaction | The next read-write transaction retries it and gets a higher lock priority; `run_transaction` sets it for you |
| `replay_commit` | Connection | `True` (default) or `False` | Run the DML of the first transaction after DDL again, once, when Cloud Spanner aborts its commit; `run_transaction` turns it off because it counts the attempts |
| `autocommit_dml_mode` | Connection | `"transactional"` (default) or `"partitioned_non_atomic"` | How DML runs under `AUTOCOMMIT` |
| `request_tag` | Statement | A string | Tag of one statement |
| `single_use_read` | Statement | `True` | Run a query as a single read, even inside a read-write transaction |

Connection options are reset when the connection returns to the pool. Changing `read_only`, `staleness` or `isolation_level` while a transaction is open raises an error.

`read_only=True` is not access control: the same credentials can still write through another connection. See [Security](../security.md#access-control).
