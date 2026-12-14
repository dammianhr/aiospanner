---
title: "API and settings reference"
description: "Reference for aiospanner: the public classes and functions from the docstrings, the type mapping, schema options and connection settings."
---

# Reference

The reference lists every public class and function, generated from the docstrings in the source, and the tables you look up while you write a model: the type mapping, the schema options and the connection settings. It tells you exact signatures, arguments and values. To learn how to use them, start with the [Tutorial](../tutorial/index.md); each page here links back to the chapter that explains it.

| Page | What it covers | Learn it in |
|---|---|---|
| [Type mapping](types.md) | Python and SQLAlchemy types, their GoogleSQL and PostgreSQL column types, and how values are read back and converted | [Models and tables](../tutorial/models.md) |
| [Schema options](schema-options.md) | The `spanner_*` arguments of `Table`, `Column`, `ForeignKeyConstraint` and `Index`, and what they render on each dialect | [Models and tables](../tutorial/models.md) |
| [Configuration and execution options](configuration.md) | The settings of a connection, the pool options and every execution option, for the engine, the data API and the DB-API | [Engine and pool options](../advanced/engine-options.md) |
| [Database](database.md) | `aiospanner.Database`, the data API | [Bulk writes with the data API](../tutorial/data-api.md) |
| [Options and results](options.md) | `DatabaseConfig`, `DatabasePath`, `ReadOptions`, `TransactionOptions`, `BatchLimits`, `Mutation`, `ResultSet` and transaction objects | [Data API in depth](../advanced/data-api.md) |
| [SQLAlchemy dialect](sqlalchemy.md) | URL and execution options, the GoogleSQL and PostgreSQL dialect classes, Spanner types, `run_transaction`, `is_aborted`, query hints | [Transactions and retries](../tutorial/transactions.md) |
| [Graph queries and schema](graph.md) | `gql()`, `graph_table()`, `quote_identifier()`, the `PropertyGraph` objects, `CreatePropertyGraph`, reflection and the Alembic operations | [Graph queries](../tutorial/graph-queries.md), [Graph schema](../tutorial/graph-schema.md) |
| [Vector search](vector.md) | `Vector` and the distance functions | [Vector search](../tutorial/vector-search.md) |
| [Async DB-API](dbapi.md) | `aiospanner.dbapi.connect`, connections and cursors | [Async DB-API](../advanced/dbapi.md) |
| [Backends](backends.md) | The `Backend` interface, `NativeBackend`, `ThreadedBackend` | [Backends](../advanced/backends.md) |
| [Errors](errors.md) | The exception hierarchy | [Errors](../advanced/errors.md) |
| [Testing](testing.md) | Emulator helpers and the pytest plugin | [Test with the emulator](../tutorial/testing.md) |
| [Versions and compatibility](compatibility.md) | Supported Python, SQLAlchemy, client and emulator versions, and what is implemented | [Connect to Cloud Spanner](../advanced/cloud.md) |
| [Glossary](glossary.md) | The terms the documentation uses | [Spanner for SQLAlchemy users](../learn/spanner.md) |
