---
description: "Insert, read, update, delete and upsert rows on Cloud Spanner with an aiospanner AsyncSession, using singers and albums."
---

# Insert and query

This page adds singers and an album, reads them back, changes and deletes rows, and inserts or updates in one statement, all with an `AsyncSession`:

```python title="docs_src/tutorial/crud.py" hl_lines="35 46-47 54 59-60 69 72-77 83 88-89"
--8<-- "tutorial/crud.py"
```

The models are the ones from [Models and tables](models.md). The script creates their tables if they do not exist, so it needs only the emulator and `DATABASE_URL` from [First steps](first-steps.md).

## Run it { #run-it }

```bash
python docs_src/tutorial/crud.py
```

```text
US singer: Ella Fitzgerald
Album 'Little Girl Blue' has an id: True
Renamed: ('Zenzile Miriam Makeba', 'ZA')
All singers: [('Billie Holiday', 'US'), ('Nina Simone', 'US'), ('Zenzile Miriam Makeba', 'ZA'), ('Édith Piaf', 'FR')]
```

`Édith` sorts after `Zenzile` because Spanner sorts strings by Unicode code point, not by language rules.

## Open sessions { #open-sessions }

```python title="docs_src/tutorial/crud.py"
--8<-- "tutorial/crud.py:34:35"
```

`async_sessionmaker` builds sessions bound to the engine. Pass `expire_on_commit=False`: with an async session, reading an expired attribute after a commit would need a database call that cannot happen implicitly, and SQLAlchemy raises `MissingGreenlet` instead.

Each `async with sessions() as session, session.begin():` block is one transaction. It commits when the block ends, and rolls back if the block raises. A session without `session.begin()`, as in the read block, still runs in a transaction that it rolls back at the end.

!!! note
    Every one of these blocks is a Spanner read-write transaction, even the ones that only read. Spanner can abort a read-write transaction and expect you to run it again. A script that runs alone never sees an abort, but an application with concurrent requests does. [Transactions and retries](transactions.md) shows how to retry, and [Read-only and stale reads](reads.md) how to read without a read-write transaction.

## Create rows { #create-rows }

```python title="docs_src/tutorial/crud.py" hl_lines="3 4 11 12"
--8<-- "tutorial/crud.py:44:55"
```

`session.add()` and `session.add_all()` stage new objects, and `session.flush()` sends their `INSERT` statements without ending the transaction. After the flush, `nina.id` holds the UUID that the `default=uuid.uuid4` of the column generated, and the album can refer to it.

The album has an identity key, so Spanner generates its `id`. The value is a large bit-reversed integer that changes on every run, so the script prints only that it exists.

!!! check
    You did not write a `RETURNING` clause. The dialect asks for the generated key with `THEN RETURN`, GoogleSQL's form of `RETURNING`, and SQLAlchemy sets it on the object.

## Read rows { #read-rows }

```python title="docs_src/tutorial/crud.py"
--8<-- "tutorial/crud.py:58:64"
```

Queries are ordinary SQLAlchemy 2 `select()` statements. `session.scalars()` returns the first column of each row, here the `Singer` objects. Every value in a `where()` is sent as a query parameter, never written into the SQL text.

## Update rows { #update-rows }

Change an attribute of a loaded object and the session writes it at commit:

```python title="docs_src/tutorial/crud.py"
--8<-- "tutorial/crud.py:67:69"
```

To update without loading the rows first, use an `update()` statement. `.returning()` gets the changed values back in the same round trip; it is rendered as `THEN RETURN`:

```python title="docs_src/tutorial/crud.py"
--8<-- "tutorial/crud.py:71:78"
```

## Delete rows { #delete-rows }

```python title="docs_src/tutorial/crud.py"
--8<-- "tutorial/crud.py:81:83"
```

`session.delete()` deletes one loaded object. A `delete()` statement deletes every row it matches. GoogleSQL requires a `WHERE` clause on `UPDATE` and `DELETE`, so the dialect adds `WHERE TRUE` to a statement without one; this is how the script clears the table when it starts:

```python title="docs_src/tutorial/crud.py"
--8<-- "tutorial/crud.py:40:41"
```

The foreign key of `albums` has `ON DELETE CASCADE`, so deleting the singers deletes their albums too. For a table too large for one transaction, see partitioned DML in [Bulk writes with the data API](data-api.md#delete-old-rows-with-partitioned-dml).

## Insert or update in one statement { #insert-or-update-in-one-statement }

GoogleSQL has `INSERT OR UPDATE`: it inserts the rows whose keys are new and updates the ones that exist. Add the prefix with `prefix_with()`:

```python title="docs_src/tutorial/crud.py"
--8<-- "tutorial/crud.py:86:96"
```

Nina Simone exists, so her `country` changes to `US`; Billie Holiday is new and is inserted.

## Insert many rows { #insert-many-rows }

The key kind decides how many statements a bulk insert takes. This script counts the `INSERT` statements SQLAlchemy sends for three singers, which have UUID keys, and for three albums, which have identity keys:

```python title="docs_src/tutorial/crud_bulk.py" hl_lines="38-41 56-60 62-66"
--8<-- "tutorial/crud_bulk.py"
```

```bash
python docs_src/tutorial/crud_bulk.py
```

```text
3 singers (UUID keys): 1 INSERT statement(s)
3 albums (identity keys): 3 INSERT statement(s)
```

SQLAlchemy knows UUID keys before the insert, so it sends all the rows in one `INSERT`. For identity keys it must match each generated key to its object, so it inserts the rows one at a time. Use UUID keys for tables you load in bulk. For large loads, use the [data API](data-api.md): it writes with mutations and splits the rows into commits that fit Spanner's limits.

## How values are converted { #how-values-are-converted }

Every value is sent with the type of its column, whether SQLAlchemy inserts one row, runs `executemany` or sends several rows in one `INSERT`, as `session.add_all()` does. A list of floats fits a `Vector` column, an `int` fits a `Float` column and a `dict` fits a `JSON` column. A `float` for a `Numeric` column is rounded to 9 decimal places; pass a `Decimal` to keep exact values. [Type mapping](../reference/types.md#value-conversion) has the rules.

## When a write fails { #when-a-write-fails }

| What you see | Cause |
|---|---|
| `IntegrityError` ... `409 UNIQUE violation on index uq_albums_singer_id_title` | A second album with the same singer and title |
| `IntegrityError` | A duplicate primary key, a foreign key that points nowhere, or `NULL` in a `NOT NULL` column |
| `DataError` | A value longer than its column, such as a 3-letter `country` in `STRING(2)` |

The transaction rolls back and nothing from it is written. [Errors](../advanced/errors.md) lists every exception.

## Recap { #recap }

- Build sessions with `async_sessionmaker(engine, expire_on_commit=False)`; each `session.begin()` block is one transaction.
- `RETURNING` works and is rendered as `THEN RETURN`; identity keys come back through it.
- `prefix_with("OR UPDATE")` inserts or updates in one statement.
- UUID keys let SQLAlchemy insert many rows in one statement; identity keys take one statement per row.

Next: [Transactions and retries](transactions.md).
