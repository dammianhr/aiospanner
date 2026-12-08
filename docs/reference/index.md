# Reference

The reference lists every public class and function, generated from the docstrings in the source, and the tables you look up while you write a model: the type mapping and the schema options. It tells you exact signatures, arguments and values. To learn how to use them, start with the [Tutorial](../tutorial/index.md); each page here links back to the chapter that explains it.

| Page | What it covers | Learn it in |
|---|---|---|
| [Type mapping](types.md) | Python and SQLAlchemy types, their GoogleSQL and PostgreSQL column types, and how values are read back and converted | [Models and tables](../tutorial/models.md) |
| [Schema options](schema-options.md) | The `spanner_*` arguments of `Table`, `Column`, `ForeignKeyConstraint` and `Index`, and what they render on each dialect | [Models and tables](../tutorial/models.md) |
| [Database](database.md) | `aiospanner.Database`, the data API | [Bulk writes with the data API](../tutorial/data-api.md) |
| [Options and results](options.md) | `DatabaseConfig`, `DatabasePath`, `ReadOptions`, `TransactionOptions`, `BatchLimits`, `Mutation`, `ResultSet` and transaction objects | [Data API in depth](../advanced/data-api.md) |
| [SQLAlchemy dialect](sqlalchemy.md) | URL and execution options, the GoogleSQL and PostgreSQL dialect classes, Spanner types, `run_transaction`, `is_aborted`, query hints | [Transactions and retries](../tutorial/transactions.md) |
| [Vector search](vector.md) | `Vector` and the distance functions | [Vector search](../tutorial/vector-search.md) |
| [Async DB-API](dbapi.md) | `aiospanner.dbapi.connect`, connections and cursors | [Async DB-API](../advanced/dbapi.md) |
| [Backends](backends.md) | The `Backend` interface, `NativeBackend`, `ThreadedBackend` | [Backends](../advanced/backends.md) |
| [Errors](errors.md) | The exception hierarchy | [Errors](../advanced/errors.md) |
| [Testing](testing.md) | Emulator helpers and the pytest plugin | [Test with the emulator](../tutorial/testing.md) |
