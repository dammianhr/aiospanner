---
description: "Cloud Spanner rules for SQLAlchemy users: three kinds of transaction, aborts and retries, sessions and the pool, and DML versus mutations."
---

# Spanner for SQLAlchemy users

Spanner speaks SQL, but a few of its rules differ from PostgreSQL and MySQL, and aiospanner shows them instead of hiding them. This page explains the ones that change how you write code. Each section is short and links to the page that covers it in depth.

You need to know SQLAlchemy's `AsyncSession` and `AsyncEngine`. You do not need to know Spanner.

## In a hurry? { #in-a-hurry }

- Spanner aborts read-write transactions that conflict. Write them as a unit of work that can run again, and run it with `run_transaction`.
- Reads that do not write take no locks when the connection is read-only.
- A primary key that only grows sends every insert to one place. Use UUIDs or identity keys.
- Mutations and DML are two ways to write. Mutations are faster for bulk loads, and DML supports `RETURNING` and reads its own writes.
- One commit has a size limit. The data API splits large writes for you.
- A schema change is not part of a data transaction.
- The emulator is not Cloud Spanner. Test the behavior that matters on a real instance.

## Three kinds of transaction { #three-kinds-of-transaction }

Spanner has three ways to read and write, and they differ in the locks they take.

| Kind | Locks | SQLAlchemy | Data API | DB-API |
|---|---|---|---|---|
| Read-write transaction | Shared locks on every row it reads, until commit | The default connection or session | `db.run_in_transaction(...)`, `db.transaction()` | The default connection |
| Snapshot | None. Every statement sees the same timestamp | `read_only=True` | `db.snapshot()` | `read_only = True` |
| Single read | None. One statement | `isolation_level="AUTOCOMMIT"`, or `single_use_read=True` on a statement | `db.execute(...)`, `db.stream(...)` | `autocommit = True`, or `single_use_read` on a cursor |

Reads in a read-write transaction block writers. Use a snapshot or a single read for any work that only reads. See [Read-only and stale reads](../tutorial/reads.md).

## Aborts and retries { #aborts-and-retries }

When two read-write transactions touch the same rows, Spanner aborts one of them. This is normal behavior, not an error in your code. aiospanner raises the abort as `OperationalError`, and `run_transaction` runs your unit of work again with a higher lock priority, so a transaction that keeps losing eventually wins.

The unit of work can run more than once, so it must not send an email or write a file. See [Transactions and retries](../tutorial/transactions.md) and [Retries name the transaction they replace](../decisions/0002-retry-priority.md).

## Sessions and the connection pool { #sessions-and-the-connection-pool }

Every connection of an engine shares one Spanner client, and both backends use the client's <dfn title="one Spanner session that many transactions use at once, so there is no session pool to size">multiplexed session</dfn>: one Spanner session that many concurrent transactions share. A pooled connection is a small object, not a network connection, so the pool limits how many transactions run at once and nothing else. There is no session pool to size. See [Size the connection pool](../advanced/engine-options.md#size-the-connection-pool) and [Backends](../advanced/backends.md).

## DML and mutations { #dml-and-mutations }

Spanner has two ways to write rows:

| | DML (`INSERT`, `UPDATE`, `DELETE`) | Mutations |
|---|---|---|
| Runs | Inside the transaction, when you send it | At commit |
| Reads its own writes | Yes | No. Reads in the transaction do not see buffered mutations |
| `RETURNING` | Yes, with `THEN RETURN` | No |
| Use it for | Application writes with SQLAlchemy | Loading or deleting many rows |

SQLAlchemy writes with DML. The data API writes with mutations through `db.insert`, `db.update`, `db.insert_or_update`, `db.replace` and `db.delete`. See [Bulk writes with the data API](../tutorial/data-api.md).

## Commit limits and partitioned DML { #commit-limits-and-partitioned-dml }

One commit accepts at most 80,000 mutations and 100 MiB. A data API write larger than that is split into several commits, so the write as a whole is not atomic. To change or delete rows across a whole table, partitioned DML applies one statement partition by partition. It is not atomic, cannot be rolled back and can apply a statement to a row more than once. See [Large writes are split into several commits](../tutorial/data-api.md#large-writes-are-split-into-several-commits) and [Isolation, autocommit and partitioned DML](../advanced/isolation.md#update-or-delete-a-whole-table).

## Schema changes are not transactional { #schema-changes-are-not-transactional }

Spanner cannot apply DDL and DML in one transaction, so DDL after DML in the same block fails. A schema change is a long-running operation, and `create_all` sends the DDL as one batch. See [Models and tables](../tutorial/models.md#create-the-tables) and [Data API in depth](../advanced/data-api.md#change-the-schema).

## Keys, key ranges and interleaved tables { #keys-key-ranges-and-interleaved-tables }

Spanner stores rows in primary key order and divides a table into key ranges. A key that only grows, such as a timestamp or a counter, sends every insert to the same key range and creates a hotspot. Use a UUID generated in Python or an identity key, which Spanner generates in bit-reversed order. An interleaved table stores its rows next to the rows of its parent table, and its primary key starts with the parent's. See [Choose the primary key](../tutorial/models.md#choose-the-primary-key) and [Schema options](../reference/schema-options.md#table-options).

## Emulator and Cloud Spanner { #emulator-and-cloud-spanner }

The emulator runs the tutorial and your tests without a cloud project. It differs from the service in places: it keeps data in memory, allows 100 databases per instance, returns the latest data for stale reads, has no `SPANNER_SYS` statistics and aborts conflicting transactions differently, so measure concurrency on Cloud Spanner. See [Limits and unsupported features](../advanced/limitations.md#where-the-emulator-differs-from-cloud-spanner) and [Connect to Cloud Spanner](../advanced/cloud.md).

Next: [Tutorial](../tutorial/index.md).
