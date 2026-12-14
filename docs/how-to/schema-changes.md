---
description: "Add a column and an index to a Cloud Spanner table that holds data, apply DDL without SQLAlchemy and fill the new column from your own code."
---

# Apply schema changes

This recipe adds a column and an index to a table that already holds data, and shows how to check the result. It runs the DDL from your own code and keeps no record of applied changes. For versioned migrations that keep that record, use [Alembic](../advanced/alembic.md).

Before you start:

- `metadata.create_all` creates the tables that are missing, with their indexes, and does nothing for a table that exists. A column or index you add to a model later needs its own DDL.
- Spanner applies a schema change as a long-running operation and limits what it can change on a table with data. [Make schema updates](https://cloud.google.com/spanner/docs/schema-updates) lists what each change allows.
- DDL and DML cannot share a transaction: DDL after DML raises `ProgrammingError`; see [Limits and unsupported features](../advanced/limitations.md).

## Add a column and an index { #add-a-column-and-an-index }

The script starts with a table as an earlier version of the app created it, then brings it up to the model. It adds the column only when reflection shows it is missing, so you can run it again.

```python title="docs_src/how_to/schema_changes.py" hl_lines="40 43 45-49"
--8<-- "how_to/schema_changes.py"
```

It prints the same lines on every run:

```text
['id', 'label', 'title']
[('Time Out', 'Columbia')]
```

How the script works:

- Reflection goes through `run_sync`, like `create_all`, because `inspect()` is a synchronous SQLAlchemy API. The dialect runs those queries as single reads outside the transaction.
- The two statements inside `engine.begin()` are collected and applied as one schema change when the block commits. If the block raises before the commit, nothing is applied. A rollback does not undo DDL that was already applied.
- The column is nullable, so the existing rows stay valid. Before you add a `NOT NULL` column, check what Spanner allows in the page linked above.

## Apply DDL without SQLAlchemy { #apply-ddl-without-sqlalchemy }

When you use the [data API](../advanced/data-api.md#change-the-schema) and no engine, `Database.update_ddl` applies a list of statements in order and waits for them to finish:

```python
await db.update_ddl(["ALTER TABLE albums ADD COLUMN label STRING(100)"])
```

If a statement fails, the ones before it stay applied. Run the statements one at a time when you need to know which one failed.

## Fill the new column { #fill-the-new-column }

A new column is `NULL` in every existing row. To give it a value across a large table, run an `UPDATE` as [partitioned DML](../advanced/isolation.md#update-or-delete-a-whole-table), which is not bound by the mutation limit. Write the statement so that running it twice gives the same result, because Spanner can apply it to a row more than once.

## Track changes yourself { #track-changes-yourself }

Nothing records which changes ran. Keep each change idempotent, as the script does by checking reflection first, or store a version number in a table of your own and apply the changes above it. For versioned migrations, with a record of what ran and a downgrade path, use [Migrations with Alembic](../advanced/alembic.md).

## Related { #related }

- [Migrations with Alembic](../advanced/alembic.md)
- [Schema options](../reference/schema-options.md)
- [Change the schema with the data API](../advanced/data-api.md#change-the-schema)
- [Limits and unsupported features](../advanced/limitations.md)
