# API reference

## Data API

::: aiospanner.database.Database

::: aiospanner.database.WriteResult

## Options and results

::: aiospanner.config.DatabaseConfig

::: aiospanner.backends.base.ReadOptions

::: aiospanner.backends.base.TransactionOptions

::: aiospanner.backends.base.Mutation

::: aiospanner.limits.BatchLimits

::: aiospanner.backends.base.ResultSet

::: aiospanner.backends.base.ReadWriteTransaction

::: aiospanner.backends.base.ReadOnlyTransaction

## SQLAlchemy

::: aiospanner.sqlalchemy.retry.run_transaction

::: aiospanner.sqlalchemy.retry.is_aborted

::: aiospanner.sqlalchemy.types.Vector

::: aiospanner.sqlalchemy.hints.force_index

::: aiospanner.sqlalchemy.hints.statement_hint

## Errors

::: aiospanner.errors
    options:
      members:
        - Error
        - DatabaseError
        - IntegrityError
        - DataError
        - ProgrammingError
        - OperationalError
        - TransactionAbortedError
        - NotSupportedError
        - InternalError
        - InterfaceError
        - ConfigurationError

## Testing

::: aiospanner.testing.emulator.create_database

::: aiospanner.testing.emulator.drop_database
