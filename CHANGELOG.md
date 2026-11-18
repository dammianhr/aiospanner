# Changelog

All notable changes to this project are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- `connect_args` of a SQLAlchemy engine accepts the `DatabaseConfig` fields other than `path`, such as `credentials` and `client_options`. `aiospanner.dbapi.connect(config=..., **options)` replaces the fields of the configuration with the options.
- `AsyncConnection.terminate()` in the DB-API closes a connection from code that cannot await.
- `raw_connection.driver_connection` of a SQLAlchemy connection returns the `aiospanner.dbapi.AsyncConnection`.

### Changed

- A check constraint or `NOT NULL` violation raises `IntegrityError` (it was `DataError` and `ProgrammingError`), and a value longer than its column raises `DataError` (it was `ProgrammingError`).
- The SQLAlchemy URL rejects unknown query string options with `ArgumentError` instead of ignoring them.
- `aiospanner.dbapi.connect()` raises `InterfaceError` for an option that is not a `DatabaseConfig` field, and when options are combined with `backend`.
- `QUALIFY` is no longer quoted as a reserved word; `GRAPH_TABLE` is.

### Fixed

- An aborted batch DML statement inside `run_in_transaction` on the native backend is retried; it failed with `IndexError` in the client's retry loop. It affected `executemany` in autocommit mode and `ReadWriteTransaction.batch_update`.
- `literal_binds` renders literals by column type: enums as their stored string, `JSON` values as `JSON '...'`, and arrays and vectors with their element type (`ARRAY<FLOAT32>[...]`). Enums raised `CompileError`, and Spanner rejected the untyped vector literal.
- `TransactionOptions.priority` applies to every statement of a read-write transaction and to the commit of `run_in_transaction` on the native backend, which ignored it.
- Committing a transaction whose only statement failed raises `InterfaceError` instead of a bare `ValueError`.
- A failed DML statement no longer marks the transaction as having written, which made later DDL in the same DB-API transaction fail.
- Connections opened in a new event loop no longer reuse the backend of a closed loop.
- A connection discarded by the SQLAlchemy pool without a graceful close releases its reference to the shared backend, which closes when it was the last one.
- The threaded backend closes its gRPC channel on `close()` and shuts its thread pool down when `open()` fails.
