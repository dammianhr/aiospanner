---
description: "Force an index or add a statement hint to a Cloud Spanner query from SQLAlchemy with the force_index and statement_hint helpers of aiospanner."
---

# Query hints

GoogleSQL hints tell Spanner's optimizer how to run a query. `aiospanner.sqlalchemy` has two helpers for `SELECT` statements: `force_index` for a table hint and `statement_hint` for a hint on the whole statement. Other dialects ignore both, so a statement with hints still compiles elsewhere. On a [PostgreSQL-dialect database](postgresql.md) the same helpers render `FROM t /*@ FORCE_INDEX=idx */` and `/*@ hint */`.

The examples use this table:

```python
from sqlalchemy import Index, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))

    __table_args__ = (Index("singers_by_name", "name"),)
```

## Force an index { #force-an-index }

`force_index(statement, table, index)` makes Spanner read `table` through `index`:

```python
from sqlalchemy import select

from aiospanner.sqlalchemy import force_index

statement = force_index(
    select(Singer.name).where(Singer.name >= "M"), Singer.__table__, "singers_by_name"
)
```

```sql
SELECT singers.name
FROM singers@{FORCE_INDEX=singers_by_name}
WHERE singers.name >= @name_1
```

- Pass the table, such as `Singer.__table__`, or an alias of it. On an alias the hint goes between the table name and the alias, where GoogleSQL expects it:

    ```python
    from sqlalchemy.orm import aliased

    s = aliased(Singer, name="s")
    statement = force_index(select(s.name), s, "singers_by_name")
    ```

    ```sql
    SELECT s.name
    FROM singers@{FORCE_INDEX=singers_by_name} AS s
    ```

- The index name is quoted like any other identifier, so a reserved word such as `order` becomes `` `order` `` and cannot change the statement.
- Pass `"_BASE_TABLE"` to make Spanner scan the table instead of an index.
- An index that does not exist fails when the statement runs, with `sqlalchemy.exc.ProgrammingError` and the message `does not have a secondary index called ...`. A name that is not a Spanner name (a letter followed by up to 127 letters, digits or underscores) raises `sqlalchemy.exc.ArgumentError` when you build the statement. That rules out the characters that would end a hint, such as a comma, `}` or `*/`.
- To give a table more hints than the index, write them with SQLAlchemy's `with_hint()`: `select(t).with_hint(t, "FORCE_INDEX=ix,GROUPBY_SCAN_OPTIMIZATION=TRUE", "spanner")`. Write the index name bare: it is quoted as above, a name you already put in quotes is kept, and the other hints are sent as written. Never build this text from untrusted input.

Approximate nearest neighbor searches need `force_index` to name the vector index; see the tutorial's [vector index chapter](../tutorial/vector-indexes.md).

## Add a statement hint { #add-a-statement-hint }

`statement_hint(statement, hint)` puts `@{hint}` in front of the statement. Call it again to add more; they are joined with commas:

```python
from aiospanner.sqlalchemy import statement_hint

statement = statement_hint(
    statement_hint(select(Singer.name), "USE_ADDITIONAL_PARALLELISM=TRUE"),
    "OPTIMIZER_VERSION=7",
)
```

```sql
@{USE_ADDITIONAL_PARALLELISM=TRUE, OPTIMIZER_VERSION=7} SELECT singers.name
FROM singers
```

The helper sends the hint text as you wrote it: it accepts any hint and checks none, and Spanner rejects an unknown or malformed hint when the statement runs. See [Query syntax: statement hints](https://cloud.google.com/spanner/docs/reference/standard-sql/query-syntax#statement_hints) for the hints Spanner accepts.

The emulator implements only some of them. It accepts `USE_ADDITIONAL_PARALLELISM`, `SCAN_METHOD` and `LOCK_SCANNED_RANGES`, and fails others, such as the `OPTIMIZER_VERSION` of the example above, with `sqlalchemy.exc.ProgrammingError` and the message `Unsupported hint`. It does the same on PostgreSQL-dialect databases.

!!! warning "Never build a hint from untrusted input"
    `statement_hint` inserts the hint into the SQL as written, without quoting or parameters, like SQLAlchemy's `with_statement_hint()`. Use fixed hint strings in your code; never build one from user input. [SECURITY.md](https://github.com/dammianhr/aiospanner/blob/main/SECURITY.md) lists every API that takes SQL as written.

A statement hint is rendered only on the outermost `SELECT`. On a subquery it is dropped without an error, so add it to the statement you execute.

## Related { #related }

- [SQLAlchemy dialect reference](../reference/sqlalchemy.md)
- [Values and identifiers](../security.md#values-and-identifiers)
- [Read-only and stale reads](../tutorial/reads.md)
- [Limits and unsupported features](limitations.md)
