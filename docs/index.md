# aiospanner

Async toolkit for [Cloud Spanner](https://cloud.google.com/spanner): a SQLAlchemy 2.1 asyncio dialect (`spanner+aiospanner`) and a data API for mutations, `BatchWrite`, partitioned DML and schema changes.

The README of the repository has the install steps and a quick start.

## Guides

- [Transactions with SQLAlchemy](transactions.md): which kind of connection to use, how to retry aborted transactions, how schema changes run and how to size the pool.
- [Data API](data-api.md): queries, transactions, mutations, bulk writes and errors without an ORM.
- [Vector search](vector-search.md): vector columns and indexes, exact and approximate nearest neighbor queries, and how to measure recall.
- [PostgreSQL-dialect databases](postgresql.md): choosing the dialect, `$1` parameters, types, DDL, SQL limits and reflection.

## Reference

- [API reference](reference.md): the public classes and functions, from their docstrings.
- [ADR-0001](decisions/0001-architecture.md): why the dialect and the DB-API are our own.
- [ADR-0002](decisions/0002-retry-priority.md): how a retried transaction keeps its lock priority.
- [ADR-0003](decisions/0003-postgresql-dialect.md): how PostgreSQL-dialect databases are supported.
