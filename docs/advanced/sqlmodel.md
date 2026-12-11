---
title: "SQLModel with Cloud Spanner"
description: "Use SQLModel models with Cloud Spanner through the spanner+aiospanner asyncio dialect."
---

# SQLModel

[SQLModel](https://sqlmodel.tiangolo.com/) models work on the `spanner+aiospanner` dialect as they are: SQLModel builds on SQLAlchemy, and the engine is a regular `AsyncEngine`. This page shows a complete program and the two things to know: use SQLModel's `AsyncSession`, and build the session factory for `run_transaction` with `class_=AsyncSession`.

Install SQLModel next to aiospanner with `pip install sqlmodel`.

## Use SQLModel with retries { #use-sqlmodel-with-retries }

```python title="docs_src/advanced/sqlmodel_songs.py" hl_lines="31 38"
--8<-- "advanced/sqlmodel_songs.py"
```

It prints:

```text
29
[('Blue Hour', 29)]
```

- SQLModel's `AsyncSession` adds `exec()`, which returns typed results for `sqlmodel.select`. It is a subclass of SQLAlchemy's `AsyncSession`, so everything else works the same.
- `run_transaction` opens a new session from the factory on each attempt. `async_sessionmaker(engine, class_=AsyncSession)` makes those sessions SQLModel sessions, so the unit of work can call `exec()`. It must not commit: `run_transaction` commits, and runs it again when Spanner aborts it.
- `create_all` runs in `engine.begin()`, so every table is created in one schema change. The `delete` in the same block works because it comes after the DDL: the dialect applies the collected DDL before the first statement that is not DDL, and the `delete` runs in a new transaction. DDL after DML in one block fails, because Spanner cannot apply both in one transaction.

## Choose column types { #choose-column-types }

SQLModel picks the SQLAlchemy type from the annotation, and the dialect maps it to a Spanner type as [Type mapping](../reference/types.md#column-types) lists: `uuid.UUID` is `UUID`, `str` is `STRING(MAX)` and, with `Field(max_length=100)`, `STRING(100)`.

For a column SQLModel cannot infer, such as a vector, pass the type explicitly with `sa_type`:

```python
from aiospanner.sqlalchemy import Vector


class Doc(SQLModel, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    embedding: list[float] | None = Field(default=None, sa_type=Vector(3))
```

Use random keys such as `uuid.uuid4` rather than sequential integers: they spread writes across key ranges, and SQLAlchemy can insert many rows in one statement when it does not wait for generated keys.

`datetime.time` and `datetime.timedelta` fields fail when the table is created, because Spanner has no `TIME` or `INTERVAL` type; see [Limits and unsupported features](limitations.md).

## Related { #related }

- [Models and tables](../tutorial/models.md)
- [Transactions and retries](../tutorial/transactions.md)
- [Type mapping](../reference/types.md)
- [Use it in a web app](../tutorial/web-app.md)
