---
title: "Cloud Spanner and aiospanner glossary"
description: "Terms used in the aiospanner docs, such as abort and backend, each defined in one sentence with a link to the page that explains it."
---

# Glossary

The terms the documentation uses, with one sentence each and a link to the page that explains them.

- **Abort:** Spanner's rejection of a read-write transaction that conflicts with another one. The unit of work runs again. See [Transactions and retries](../tutorial/transactions.md).
- **Backend:** the code that talks to the Spanner client. `native` uses the asyncio client, and `threaded` runs the synchronous client in a thread pool. See [Backends](../advanced/backends.md).
- **Data API:** `aiospanner.Database`, which runs SQL and mutations without an ORM. See [Bulk writes with the data API](../tutorial/data-api.md).
- **Emulator:** the Cloud Spanner emulator, a local server for tests and the tutorial. See [Limits and unsupported features](../advanced/limitations.md#where-the-emulator-differs-from-cloud-spanner).
- **GQL:** the Graph Query Language that Spanner Graph runs, written as text and bound with `@name` parameters. `gql()` builds a statement from it and `graph_table()` puts it in a `FROM` clause. See [Graph queries](../tutorial/graph-queries.md).
- **Interleaved table:** a table stored next to the rows of its parent, set with `spanner_interleave_in`. See [Schema options](schema-options.md#table-options).
- **Key range:** a contiguous range of primary keys. Spanner divides a table into key ranges, which it calls splits, so a key that only grows sends every insert to the same one. See [Models and tables](../tutorial/models.md#choose-the-primary-key).
- **Multiplexed session:** a Spanner session that many concurrent transactions share, so there is no session pool to size. See [Backends](../advanced/backends.md).
- **Mutation:** a write that Spanner applies at commit, without reading first. See [Bulk writes with the data API](../tutorial/data-api.md#write-rows-with-mutations).
- **Partitioned DML:** an `UPDATE` or `DELETE` that Spanner applies partition by partition, without atomicity across the table. See [Isolation, autocommit and partitioned DML](../advanced/isolation.md#update-or-delete-a-whole-table).
- **Property graph:** a graph that Spanner Graph defines over tables: node tables, edge tables, and the labels and properties they expose. `PropertyGraph` declares one next to the tables. See [Graph schema](../tutorial/graph-schema.md).
- **Read-only connection:** a connection with `read_only=True`, whose transactions are read-only snapshots that take no locks. See [Read-only and stale reads](../tutorial/reads.md).
- **Read-write transaction:** the default transaction. It locks the rows it touches and can be aborted. See [Transactions and retries](../tutorial/transactions.md).
- **Single read:** a read-only transaction that runs one statement and can use bounded staleness. Spanner and the `single_use_read` option call it single-use. See [Read-only and stale reads](../tutorial/reads.md).
- **Snapshot:** a read-only transaction that runs several statements, all at the same timestamp. See [Data API in depth](../advanced/data-api.md#read-several-queries-at-one-timestamp).
- **Split:** in the documentation of aiospanner, the division of a large write into several commits that fit Spanner's limits. Spanner's own splits are key ranges. See [Bulk writes with the data API](../tutorial/data-api.md).
- **Staleness:** how old the data of a read may be. A strong read, the default, sees everything committed. See [Read-only and stale reads](../tutorial/reads.md#read-data-as-it-was).
- **Unit of work:** the function you pass to `run_transaction`. It can run more than once, so it must not have effects outside the transaction. See [Transactions and retries](../tutorial/transactions.md#rules-for-the-unit-of-work).
