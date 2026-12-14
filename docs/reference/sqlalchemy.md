---
description: "Reference for the spanner+aiospanner SQLAlchemy dialect: URL and execution options, dialect classes, retries, query hints and reflection."
---

# SQLAlchemy dialect

The `spanner+aiospanner` dialect, its types, retries and query hints. Learn it in the [Tutorial](../tutorial/index.md), starting with [First steps](../tutorial/first-steps.md), and in [Engine and pool options](../advanced/engine-options.md). [Configuration and execution options](configuration.md) lists every setting.

```python
from aiospanner.sqlalchemy import run_transaction, is_aborted, force_index, statement_hint
```

## URL and execution options { #url-and-execution-options }

::: aiospanner.sqlalchemy.dialect
    options:
      members: false
      show_root_heading: false
      show_root_toc_entry: false

## Dialect classes { #dialect-classes }

::: aiospanner.sqlalchemy.dialect.SpannerDialect
    options:
      members: false

::: aiospanner.sqlalchemy.postgresql.SpannerPGDialect
    options:
      members: false

## Retries { #retries }

::: aiospanner.sqlalchemy.retry.run_transaction

::: aiospanner.sqlalchemy.retry.is_aborted

## Query hints { #query-hints }

::: aiospanner.sqlalchemy.hints.force_index

::: aiospanner.sqlalchemy.hints.statement_hint

## Reflection { #reflection }

On GoogleSQL databases, reflection finds tables, views and indexes whatever the case of the name you ask for, as GoogleSQL does: `Table("singers", metadata, autoload_with=conn)` reflects a table created as `Singers`, and `has_table()` and `has_index()` agree. Reflected foreign keys keep `NOT ENFORCED` as `spanner_not_enforced=True`, so `create_all()` on reflected metadata recreates them as informational keys. PostgreSQL-dialect databases compare names exactly.

::: aiospanner.sqlalchemy.reflection.SpannerReflectionMixin.get_vector_indexes

## Types { #types }

SQLAlchemy's generic types (`String`, `Integer`, `Uuid`, `JSON`...) map to Spanner types on their own. Import these when you want the Spanner type name in your model. `Vector` is on the [Vector search](vector.md) page.

::: aiospanner.sqlalchemy.types
    options:
      members:
        - INT64
        - FLOAT64
        - FLOAT32
        - NUMERIC
        - STRING
        - BYTES
        - BOOL
        - DATE
        - TIMESTAMP
        - JSON
        - UUID
        - ARRAY
      show_root_heading: false
      show_root_toc_entry: false
