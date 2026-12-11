# Architecture

aiospanner is a set of layers over the official `google-cloud-spanner` client. Each layer talks only to the one below it, and exactly one layer talks to the client. This document says where things live and which rules hold across the code. [ADR-0001](docs/decisions/0001-architecture.md) records why it is built this way, [ADR-0002](docs/decisions/0002-retry-priority.md) how retries keep their lock priority, [ADR-0003](docs/decisions/0003-postgresql-dialect.md) how the PostgreSQL dialect is added, [ADR-0004](docs/decisions/0004-alembic.md) how Alembic migrations run, [ADR-0005](docs/decisions/0005-fastapi.md) how the FastAPI integration is packaged, and [ADR-0006](docs/decisions/0006-spanner-graph.md) what Spanner Graph does on the emulator and how it is added.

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
| SQL, DDL, type and literal rendering for PostgreSQL-dialect databases; `SpannerPGDialect` | `src/aiospanner/sqlalchemy/postgresql.py` |
| SQLAlchemy types and their Spanner parameter types | `src/aiospanner/sqlalchemy/types.py` |
| Index and statement hints: `force_index`, `statement_hint` | `src/aiospanner/sqlalchemy/hints.py` |
| Vector distance functions; vector index DDL is in `compiler.py` | `src/aiospanner/sqlalchemy/vector.py` |
| Spanner Graph queries: `gql()`, `graph_table()`, `quote_identifier()`; the parameter lexer is `find_parameters` in `src/aiospanner/dbapi/_statements.py` | `src/aiospanner/sqlalchemy/graph.py` |
| Property graph definitions, `CREATE`/`DROP PROPERTY GRAPH` and the `MetaData` hooks that create graphs after their tables and drop them before | `src/aiospanner/sqlalchemy/property_graph.py` |
| Parsing `PROPERTY_GRAPH_METADATA_JSON` into sorted, comparable `Reflected*` dicts; the reflection methods are in `reflection.py` | `src/aiospanner/sqlalchemy/graph_reflection.py` |
| Reflection over `INFORMATION_SCHEMA` | `src/aiospanner/sqlalchemy/reflection.py` |
| Retrying a SQLAlchemy unit of work | `src/aiospanner/sqlalchemy/retry.py` |
| Alembic: the `spanner` DDL implementation, version table and column alterations | `src/aiospanner/alembic/impl.py` |
| Alembic autogenerate: vector index comparison and the property graph comparator | `src/aiospanner/alembic/autogenerate.py` |
| Alembic `create_property_graph` and `drop_property_graph`, and how autogenerate renders them | `src/aiospanner/alembic/ops.py` |
| Graph signatures (declared and reflected graphs reduced to what Spanner reports), the explicit snapshot a migration records, and what a graph uses | `src/aiospanner/alembic/graphs.py` |
| FastAPI: the lifespan that opens the `Database` and the engine over one client | `src/aiospanner/fastapi/lifespan.py` |
| FastAPI: session, reader and data API dependencies | `src/aiospanner/fastapi/dependencies.py` |
| FastAPI: the error to HTTP status mapping and its handlers | `src/aiospanner/fastapi/errors.py` |
| Emulator helpers and the pytest plugin; they create databases with the synchronous client | `src/aiospanner/testing/` |

## Invariants

These hold everywhere. The code cannot show them by itself, because several are about what is absent.

1. **One module imports the asyncio client.** Only `src/aiospanner/backends/native.py` imports `google.cloud.spanner_v1.AsyncClient` or anything under `google.cloud.spanner_v1._async`. That API is experimental upstream; keeping it in one module is what lets `ThreadedBackend` replace it.
2. **The dialect and the DB-API are our own.** Nothing imports `google.cloud.spanner_dbapi` or `sqlalchemy-spanner`.
3. **Core modules import without extras.** Optional packages are imported lazily or inside their own subpackage.
4. **Values are bound, identifiers are quoted.** Executing a statement binds every value as a query parameter. Literals are rendered only where binding is impossible: with `literal_binds` and in DDL. Identifiers cannot be bound, so the dialect's identifier preparer quotes them, escaping backslashes and backticks (the PostgreSQL dialect uses double quotes and doubles embedded ones); `force_index()` stores the raw name and each compiler quotes it the same way. Parameter names come from column keys, so the compiler reduces them to ASCII letters, digits and underscores.
5. **The backend is the conversion boundary for values and errors.** Above it, values are plain Python (`bytes`, `dict`, `list`) and exceptions are aiospanner's; `google.api_core` exceptions do not leak upward. Parameter types and `Column.type` are the exception: they are the client's `Type` objects.
6. **DDL and DML never share a transaction.** Spanner cannot apply both atomically. The DB-API buffers DDL and applies it with one `update_ddl` call. When the transaction already wrote, applying the buffer raises `ProgrammingError` and discards it.
7. **Reflection runs outside the read-write transaction.** `INFORMATION_SCHEMA` queries run as single reads: Spanner rejects them in read-write transactions.
8. **A unit of work is replayed only by an explicit helper.** An aborted transaction surfaces as `TransactionAbortedError`, and only `run_transaction` or `run_in_transaction` run a unit again, always the whole unit. The implicit retries are an autocommit DML statement, which is a unit of one, and, once, the first read-write statement after a connection applied DDL when that statement opened its transaction: Cloud Spanner can abort the first transaction after a schema change, and nothing was read or written in it yet. The commit of that transaction is replayed once too, when it ran only DML without `THEN RETURN`, and only if every statement affects the same number of rows as before; `replay_commit=False`, which `run_transaction` sets because it counts the attempts, turns it off. A mutation commit that inserts runs in a transaction begun for it, which is retried on abort like `run_in_transaction`: its unit is the buffered mutations, with no reads, so replaying it is safe.
9. **Connections to the same database share one backend per event loop.** A backend owns a gRPC channel and a multiplexed session, and an asyncio client cannot move between loops.
10. **Every bind sent to Spanner carries its declared type whenever the statement is compiled, on every execution path (single, executemany, insertmanyvalues).** A type inferred from the Python value is wrong for several column types: a list of floats becomes `ARRAY<FLOAT64>`, which a `FLOAT32` vector column rejects, and a serialized `JSON` value becomes a `STRING`. The dialect passes the type of each bound parameter through `setinputsizes`, re-keying the input sizes of insertmanyvalues batches to the names those batches execute with, and `params.to_spanner_value` gives each value the Python type the client encodes as that type expects. Types are inferred only for values nothing declares: data API parameters missing from `param_types`, a `text()` bind with no type, and everything sent through `exec_driver_sql()`. SQLAlchemy does not call `setinputsizes` for `text()` even when a `bindparam()` has a type, so `SpannerExecutionContext._prepare_set_input_sizes` makes it. `tests/unit/test_insertmanyvalues.py` checks that every executed parameter is declared, and `tests/unit/test_text_bind_types.py` that the typed binds of `text()` are. On PostgreSQL databases the parameters are numbered (`$1` in the SQL, `p1` in the parameter map and in the input sizes), and `tests/unit/test_pg_insertmanyvalues.py` does the same check for them.

## Cross-cutting behavior

- **Sessions.** The client manages sessions and uses multiplexed sessions, so aiospanner has no session pool. The SQLAlchemy pool holds lightweight connection objects over the shared backend.
- **Errors.** `errors.translate_error` maps `google.api_core` exceptions to a PEP 249 hierarchy, keeping the original as `__cause__`. Spanner reports constraint violations with generic status codes, so some mappings read the message.
- **Type conversion.** Results resolve the conversion of each column once per result set. Reading a Spanner type object is far slower than converting a value, so nothing inspects a type per value.
- **Private parts of the client.** A few places reach into the client where it offers no public way: closing the gRPC transport and the database admin client's transport (`database._instance._client._database_admin_api`), stopping session maintenance on the threaded backend, the `TransactionType` that the native backend imports from the client's private asyncio package, and the two transaction attributes that link a retry to the transaction it replaces ([ADR-0002](docs/decisions/0002-retry-priority.md)). They are the first places to check when upgrading `google-cloud-spanner`.
- **Private parts of Alembic.** `aiospanner.alembic.impl` calls `DefaultImpl._exec` and builds on the `alembic.ddl.base` constructs and helpers (`AlterColumn`, `ColumnDefault`, `format_type`, `format_server_default`). The `<2` pin bounds them; check them first when raising it.
- **Private parts of SQLAlchemy.** Besides the hooks a dialect is meant to override, the dialect relies on SQLAlchemy 2.1 internals. The `<2.2` pin bounds them; check them first when raising that pin.
  - `SpannerExecutionContext._prepare_set_input_sizes` clears `is_text` while it calls the base method, which returns nothing for a plain-text statement, so the typed binds of `text()` are declared (invariant 10). It reads `compiled.isplaintext`; `tests/unit/test_text_bind_types.py` fails if SQLAlchemy changes the method.
  - `SpannerDialect._deliver_insertmanyvalues_batches` wraps a private method to fix the names of insertmanyvalues input sizes (invariant 10). It reads the `_InsertManyValuesBatch` fields, and to refuse a parameter that a row parameter would overwrite it reads `compiled._insertmanyvalues.insert_crud_params` (the bind keys of `VALUES`) and `compiled.escaped_bind_names`.
  - `SpannerPGDialect._deliver_insertmanyvalues_batches` wraps the same private method for the positional `numeric_dollar` paramstyle ([ADR-0003](docs/decisions/0003-postgresql-dialect.md)). SQLAlchemy repeats the whole input-size list for each row of a batch, although parameters outside `VALUES` appear once ahead of the rows; it reads `compiled._insertmanyvalues.num_positional_params_counted` to rebuild the list. `SpannerPGSQLCompiler` extends the PostgreSQL dialect's `PGCompiler` and reads `_backslash_escapes` and `_supports_jsonb_subscripting` from the dialect.
  - `SpannerSQLCompiler._init_bind_translate` replaces the private `_bind_translate_re` and `_bind_translate_chars` class attributes, which SQLAlchemy builds from `bindname_escape_characters`, to restrict parameter names to an allowlist.

## Glossary

- **Backend:** an implementation of `backends.base.Backend`; the code that talks to the client.
- **Mutation:** a write applied at commit time without reading first.
- **Multiplexed session:** a Spanner session that many concurrent transactions share.
- **Single read:** a read-only transaction that runs one statement and can use bounded staleness. Spanner and the `single_use_read` option call it single-use.
- **Partitioned DML:** an `UPDATE` or `DELETE` that Spanner applies partition by partition, without atomicity across the table.
