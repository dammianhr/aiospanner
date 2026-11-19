# Changelog

All notable changes to this project are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- The package is licensed under the Apache License 2.0: a `LICENSE` file at the repository root, shipped in the wheel and the sdist, and the `license` and `license-files` metadata (`License-Expression: Apache-2.0`).
- Project URLs in the package metadata: homepage, repository, issues, changelog and documentation.
- Vector search helpers in `aiospanner.sqlalchemy`. `cosine_distance`, `euclidean_distance` and `dot_product` render `COSINE_DISTANCE`, `EUCLIDEAN_DISTANCE` and `DOT_PRODUCT` for K-nearest neighbors queries. `approx_cosine_distance`, `approx_euclidean_distance` and `approx_dot_product` render the `APPROX_*` functions for approximate nearest neighbors queries, with `options => JSON '{"num_leaves_to_search": N}'` or `JSON '{"pct_leaves_to_search": P}'`. Spanner requires one search option, so they take exactly one of the keyword arguments `num_leaves_to_search` (a positive `int`) and `pct_leaves_to_search` (above 0.0 and at most 100.0, always rendered with a decimal point), and one argument must reference a column. One argument must be an expression of `Vector` or float `ARRAY` type; a list, tuple or numpy array on the other side is bound with that type, so it is sent as `ARRAY<FLOAT32>` or `ARRAY<FLOAT64>` like the column, with every element converted to `float`. Invalid arguments raise `InvalidVectorQueryError` when the function is built: no vector expression, a value that is not a vector of finite numbers (an empty vector, a numpy scalar, `None`, NaN or infinite elements), a length that differs from the column's dimensions, a zero vector for a cosine distance, or two `Vector` arguments of different dimensions or element type. The functions compile for the Spanner dialect only.
- Vector index DDL: `Index(..., spanner_vector=True, spanner_distance_type="COSINE")` renders `CREATE VECTOR INDEX`, so `metadata.create_all()` and `Index.create()` create it. `spanner_tree_depth`, `spanner_num_leaves`, `spanner_num_branches`, `spanner_disable_search` and `spanner_storing` set the options and stored columns; `spanner_num_branches` needs `spanner_tree_depth=3` and must be fewer than `spanner_num_leaves`. The embedding column comes first and further plain columns become extra key columns (`ON docs (embedding, category)`). A nullable embedding gets the `WHERE embedding IS NOT NULL` that Spanner requires, and `spanner_null_filtered_columns` adds `AND column IS NOT NULL` for key or `STORING` columns. An invalid option, an embedding that is not a `Vector`, an array, vector or `JSON` extra key column, or a `UNIQUE`, `NULL_FILTERED` or interleaved vector index raises `CompileError`. Vector indexes stay out of `get_indexes()`; `get_vector_indexes()` reflects them.
- The `vector-search` keyword is back in the package metadata.

### Changed

- The package metadata no longer lists the `fastapi`, `alembic` and `vector-search` keywords or the `Framework :: FastAPI` classifier. They come back with the integrations that implement them.

### Fixed

- `IS NULL` and `IS NOT NULL` on a `Vector` column, and ORM aliasing and statement traversal of one, no longer emit a SQLAlchemy 2.1 deprecation warning: `Vector` declares its operator classes.
- A `google.auth` exception, such as `DefaultCredentialsError` when no credentials are found, raises `OperationalError` on both backends instead of escaping raw. It applies when `open()` creates the client and when a call to Spanner raises a `google.auth` exception directly; a token refresh that fails inside a gRPC call still surfaces as the gRPC status of that call. The message keeps the original text and adds a hint for missing credentials, a failed refresh or an unreachable credentials endpoint; the original exception is kept as `__cause__`. Code that caught `google.auth` exceptions should catch `OperationalError` and inspect `__cause__`. Through SQLAlchemy it surfaces as `sqlalchemy.exc.OperationalError`.
- The native backend no longer translates exceptions raised by the caller's unit of work in `run_in_transaction` or by the block of a read-only transaction, matching the threaded backend: they propagate untouched. Errors of the statements inside, and of the client's begin, commit and snapshot calls, are still translated.

## [0.1.0.dev1] - 2026-11-18

### Added

- Retries tell Spanner which transaction they replace, so Spanner raises their lock priority. It applies to `aiospanner.sqlalchemy.run_transaction` and to `run_in_transaction` on the threaded backend; the native backend already did it through the client. See ADR-0002.
- `ReadWriteTransaction.transaction_id`, `Backend.begin(retry_of=...)`, `Database.transaction(retry_of=...)`, `TransactionAbortedError.transaction_id`, the `retry_of` attribute of a DB-API connection and the `retry_of` connection execution option, for retries written by hand.
- Documentation: a quick start in the README, guides for transactions with SQLAlchemy and for the data API, an API reference, `ARCHITECTURE.md` and `CONTRIBUTING.md`.
- An `aiospanner` error that interrupts a write split into several commits (`Database.write()`, `insert()`, `update()`, `insert_or_update()`, `replace()` and `delete()`) carries the `WriteResult` of the commits that were applied in `partial_result`. Any exception in that case gets a note with the counts.
- `connect_args` of a SQLAlchemy engine accepts the `DatabaseConfig` fields other than `path`, such as `credentials` and `client_options`. `aiospanner.dbapi.connect(config=..., **options)` replaces the fields of the configuration with the options.
- `AsyncConnection.terminate()` in the DB-API closes a connection from code that cannot await.
- `raw_connection.driver_connection` of a SQLAlchemy connection returns the `aiospanner.dbapi.AsyncConnection`.
- A `cloud` test suite (`tests/cloud/`) that runs the data API, reads, transactions, access control, vector search and SQLAlchemy against a real Cloud Spanner instance. It runs only with `--run-cloud`, takes the instance from `AIOSPANNER_CLOUD_INSTANCE` (`projects/<project>/instances/<instance>`) and authenticates with Application Default Credentials. It creates databases named `aiosp-<yymmddhhmm>-<hex>` (UTC) and drops them when the session ends; a `CloudCleanupWarning` names any it could not drop. Prerequisites: `SPANNER_EMULATOR_HOST` unset or empty (with `--run-cloud` a non-empty value fails the run), an Enterprise-edition instance for the vector index, and an Application Default Credentials principal that can create and drop databases and use the fine-grained access control role of the access control tests.

### Changed

- Query results resolve the conversion of each column once per result set instead of once per value. Rows without `BYTES`, `JSON` or array columns are returned as they come from the client: 50,000 rows of six plain columns take 2 ms instead of 460 ms.
- Arrays of plain values, such as embeddings, are bound without converting each element: a 768-dimension vector bound with its declared type takes 12 µs instead of 1.1 ms.
- Reflection asks `INFORMATION_SCHEMA` for the table and view names once per inspector and for the indexes once, instead of once per reflected aspect. A `MetaData.reflect(views=True)` of four tables runs 8 queries instead of 23. `Inspector.has_table()`, `has_index()` and `has_sequence()` are cached like the other inspector methods: after DDL, call `Inspector.clear_cache()` or use a new inspector. `create_all()` and Alembic are not affected, because they ask the dialect directly.
- A check constraint or `NOT NULL` violation raises `IntegrityError` (it was `DataError` and `ProgrammingError`), and a value longer than its column raises `DataError` (it was `ProgrammingError`).
- The SQLAlchemy URL rejects unknown query string options with `ArgumentError` instead of ignoring them.
- `aiospanner.dbapi.connect()` raises `InterfaceError` for an option that is not a `DatabaseConfig` field, and when options are combined with `backend`.
- `QUALIFY` is no longer quoted as a reserved word; `GRAPH_TABLE` is.
- `PERMISSION_DENIED` from Spanner, such as a database role without the needed grant, now raises `ProgrammingError` instead of `OperationalError`, as other PEP 249 drivers do for missing privileges. Through SQLAlchemy it surfaces as `sqlalchemy.exc.ProgrammingError`. `UNAUTHENTICATED` still raises `OperationalError`.

### Removed

- The `otel` extra, which no code used.

### Fixed

- A write split into several commits starts no further commit after one fails. The remaining commits used to keep running in the background after the error was raised, at any `concurrency`.
- An aborted batch DML statement inside `run_in_transaction` on the native backend is retried; it failed with `IndexError` in the client's retry loop. It affected `executemany` in autocommit mode and `ReadWriteTransaction.batch_update`.
- `literal_binds` renders literals by column type: enums as their stored string, `JSON` values as `JSON '...'`, and arrays and vectors with their element type (`ARRAY<FLOAT32>[...]`). Enums raised `CompileError`, and Spanner rejected the untyped vector literal.
- `TransactionOptions.priority` applies to every statement of a read-write transaction and to the commit of `run_in_transaction` on the native backend, which ignored it.
- Committing a transaction whose only statement failed raises `InterfaceError` instead of a bare `ValueError`.
- A failed DML statement no longer marks the transaction as having written, which made later DDL in the same DB-API transaction fail.
- Connections opened in a new event loop no longer reuse the backend of a closed loop.
- A connection discarded by the SQLAlchemy pool without a graceful close releases its reference to the shared backend, which closes when it was the last one.
- The threaded backend closes its gRPC channel on `close()` and shuts its thread pool down when `open()` fails.
- Opening a database now raises `ConfigurationError` when `SPANNER_EMULATOR_HOST` would override the configuration: when the variable is set, even to an empty value, and the configuration has no emulator host, or when it is non-empty and differs from the configured `emulator_host`. google-cloud-spanner reads the variable itself and ignores any other host, so `emulator_host=None` still reached the emulator, a different `emulator_host` was silently ignored, and an empty value failed with "Failed to create channel to ''". `DatabaseConfig` treats an empty variable as unset.
- Change stream queries raise `NotSupportedError`, with the original `OverflowError` as `__cause__`, instead of an `OverflowError` outside the PEP 249 hierarchy: google-cloud-spanner cannot decode their result metadata ([googleapis/google-cloud-python#19127](https://github.com/googleapis/google-cloud-python/issues/19127)).
