# Architecture

aiospanner is a set of layers over the official `google-cloud-spanner` client. Each layer talks only to the one below it, and exactly one layer talks to the client. This document says where things live and which rules hold across the code. [ADR-0001](docs/decisions/0001-architecture.md) records why it is built this way, and [ADR-0002](docs/decisions/0002-retry-priority.md) how retries keep their lock priority.

## Layers

```mermaid
flowchart TD
    app[Application]
    dialect["SQLAlchemy dialect<br/>aiospanner.sqlalchemy"]
    dbapi["Async DB-API<br/>aiospanner.dbapi"]
    data["Data API<br/>aiospanner.Database"]
    backend["Backend interface<br/>aiospanner.backends.base"]
    native["NativeBackend<br/>asyncio client"]
    threaded["ThreadedBackend<br/>sync client in a thread pool"]
    spanner[(Cloud Spanner)]

    app --> dialect
    app --> data
    dialect --> dbapi
    dbapi --> backend
    data --> backend
    backend --> native
    backend --> threaded
    native --> spanner
    threaded --> spanner
```

An application uses the dialect, the data API or both. Both end in a `Backend`, which is the only code that runs statements through `google-cloud-spanner`. Everything above a backend gets plain Python values and aiospanner exceptions, so the two backends are interchangeable.

## Codemap

Where to look for what:

| To change... | Look in |
|---|---|
| What a backend must offer, and the option and result types | `src/aiospanner/backends/base.py` |
| How the asyncio client is called | `src/aiospanner/backends/native.py` |
| How the synchronous client is run in threads | `src/aiospanner/backends/threaded.py` |
| Code both backends share: transaction lifecycle, option mapping, retry loop | `src/aiospanner/backends/_common.py` |
| Conversion of Python values to parameters and of results back | `src/aiospanner/params.py` |
| Mapping of Spanner errors to the exception hierarchy | `src/aiospanner/errors.py` |
| Commit limits and how writes are split into commits | `src/aiospanner/limits.py` |
| The data API: queries, transactions, mutations, bulk DML, DDL | `src/aiospanner/database.py` |
| Connection settings and the database path | `src/aiospanner/config.py` |
| Routing of a statement to a query, DML or DDL call; transaction state of a connection | `src/aiospanner/dbapi/connection.py` |
| Classifying text SQL and splitting scripts | `src/aiospanner/dbapi/_statements.py` |
| Sharing one backend among connections | `src/aiospanner/dbapi/_registry.py` |
| URL parsing, execution options, pool and isolation levels | `src/aiospanner/sqlalchemy/dialect.py` |
| SQL, DDL and type rendering for GoogleSQL | `src/aiospanner/sqlalchemy/compiler.py` |
| SQLAlchemy types and their Spanner parameter types | `src/aiospanner/sqlalchemy/types.py` |
| Vector distance functions; vector index DDL is in `compiler.py` | `src/aiospanner/sqlalchemy/vector.py` |
| Reflection over `INFORMATION_SCHEMA` | `src/aiospanner/sqlalchemy/reflection.py` |
| Retrying a SQLAlchemy unit of work | `src/aiospanner/sqlalchemy/retry.py` |
| Emulator helpers and the pytest plugin; they create databases with the synchronous client | `src/aiospanner/testing/` |

## Invariants

These hold everywhere. The code cannot show them by itself, because several are about what is absent.

1. **One module imports the asyncio client.** Only `src/aiospanner/backends/native.py` imports `google.cloud.spanner_v1.AsyncClient` or anything under `google.cloud.spanner_v1._async`. That API is experimental upstream; keeping it in one module is what lets `ThreadedBackend` replace it.
2. **The dialect and the DB-API are our own.** Nothing imports `google.cloud.spanner_dbapi` or `sqlalchemy-spanner`.
3. **Core modules import without extras.** Optional packages are imported lazily or inside their own subpackage.
4. **Values are bound, identifiers are quoted.** Executing a statement binds every value as a query parameter. Literals are rendered only where binding is impossible: with `literal_binds` and in DDL. Identifiers cannot be bound, so the dialect's identifier preparer quotes them.
5. **The backend is the conversion boundary for values and errors.** Above it, values are plain Python (`bytes`, `dict`, `list`) and exceptions are aiospanner's; `google.api_core` exceptions do not leak upward. Parameter types and `Column.type` are the exception: they are the client's `Type` objects.
6. **DDL and DML never share a transaction.** Spanner cannot apply both atomically. The DB-API buffers DDL and applies it with one `update_ddl` call. When the transaction already wrote, applying the buffer raises `ProgrammingError` and discards it.
7. **Reflection runs outside the read-write transaction.** `INFORMATION_SCHEMA` queries run as single-use read-only reads: Spanner rejects them in read-write transactions.
8. **A unit of work is replayed only by an explicit helper.** An aborted transaction surfaces as `TransactionAbortedError`, and only `run_transaction` or `run_in_transaction` run a unit again, always the whole unit. The one implicit retry is an autocommit DML statement, which is a unit of one.
9. **Connections to the same database share one backend per event loop.** A backend owns a gRPC channel and a multiplexed session, and an asyncio client cannot move between loops.

## Cross-cutting behavior

- **Sessions.** The client manages sessions and uses multiplexed sessions, so aiospanner has no session pool. The SQLAlchemy pool holds lightweight connection objects over the shared backend.
- **Errors.** `errors.translate_error` maps `google.api_core` exceptions to a PEP 249 hierarchy, keeping the original as `__cause__`. Spanner reports constraint violations with generic status codes, so some mappings read the message.
- **Type conversion.** Results resolve the conversion of each column once per result set. Reading a Spanner type object is far slower than converting a value, so nothing inspects a type per value.
- **Private parts of the client.** A few places reach into the client where it offers no public way: closing the gRPC transport, stopping session maintenance on the threaded backend, the `TransactionType` that the native backend imports from the client's private asyncio package, and the two transaction attributes that link a retry to the transaction it replaces ([ADR-0002](docs/decisions/0002-retry-priority.md)). They are the first places to check when upgrading `google-cloud-spanner`.

## Glossary

- **Backend:** an implementation of `backends.base.Backend`; the code that talks to the client.
- **Mutation:** a write applied at commit time without reading first.
- **Multiplexed session:** a Spanner session that many concurrent transactions share.
- **Single-use read:** a read-only transaction that runs one statement and can use bounded staleness.
- **Partitioned DML:** an `UPDATE` or `DELETE` that Spanner applies partition by partition, without atomicity across the table.
