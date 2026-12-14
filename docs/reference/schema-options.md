---
description: "The spanner_* options for SQLAlchemy tables, columns, foreign keys and indexes: interleaved tables, row deletion policies and vector indexes."
---

# Schema options

The `spanner_*` keyword arguments that `Table`, `Column`, `ForeignKeyConstraint` and `Index` accept. They set what only Spanner has: interleaved tables, row deletion policies, commit timestamps, stored index columns and vector indexes. Each option works on both GoogleSQL and [PostgreSQL-dialect databases](../advanced/postgresql.md), and the tables below show what each one renders.

Learn to use them in [Models and tables](../tutorial/models.md) and [Vector indexes](../tutorial/vector-indexes.md).

## Table options { #table-options }

Pass them to `Table(...)`, or in `__table_args__` of a declarative model.

| Option | Value | GoogleSQL | PostgreSQL dialect |
|---|---|---|---|
| `spanner_interleave_in` | The parent table, as a name or a `Table` | `INTERLEAVE IN PARENT parent` | Same |
| `spanner_interleave_on_delete_cascade` | `True` or `False` (default). Only with `spanner_interleave_in` | `ON DELETE CASCADE` after the parent | Same |
| `spanner_row_deletion_policy` | `(column, days)`: the timestamp column and the age in days | `ROW DELETION POLICY (OLDER_THAN(column, INTERVAL n DAY))` | `TTL INTERVAL 'n days' ON column` |

Spanner requires the primary key of an interleaved table to start with the parent's key columns.

```python
Table(
    "events",
    metadata,
    Column("user_id", BigInteger, primary_key=True),
    Column("event_id", BigInteger, primary_key=True),
    Column("at", DateTime, nullable=False),
    spanner_interleave_in="users",
    spanner_interleave_on_delete_cascade=True,
    spanner_row_deletion_policy=("at", 30),
)
```

## Column options { #column-options }

| Option | Value | GoogleSQL | PostgreSQL dialect |
|---|---|---|---|
| `spanner_allow_commit_timestamp` | `True` or `False` (default) | `OPTIONS (allow_commit_timestamp = true)` | The column type becomes `spanner.commit_timestamp`. A column that is not a `DateTime` raises `CompileError` |

## Column defaults { #column-defaults }

A plain string `server_default` on an integer, float, numeric or boolean column is read as a value of that type (`server_default="0"` is `DEFAULT (0)`), because Spanner rejects a string literal there. `"true"`, `"false"`, `"1"` and `"0"` are the boolean values. A string that is not a value of the column's type raises `CompileError`. On other column types a string stays a string literal, and `sa.text(...)` writes a SQL expression.

## Foreign key options { #foreign-key-options }

| Option | Value | GoogleSQL | PostgreSQL dialect |
|---|---|---|---|
| `spanner_not_enforced` | `True` or `False` (default) | `NOT ENFORCED`: an informational foreign key that Spanner does not check | Raises `CompileError`: PostgreSQL-dialect databases have no such key |

`ondelete` takes `CASCADE` or `NO ACTION` on GoogleSQL, and also `SET NULL` on PostgreSQL-dialect databases. Any other action raises `CompileError`, and so does any `ON UPDATE` other than `NO ACTION`, on both dialects.

## Index options { #index-options }

| Option | Value | GoogleSQL | PostgreSQL dialect |
|---|---|---|---|
| `spanner_storing` | Column names or columns to copy into the index | `STORING (...)` | `INCLUDE (...)` |
| `spanner_null_filtered` | `True` or `False` (default) | `CREATE NULL_FILTERED INDEX` | `WHERE column IS NOT NULL` for every indexed column. Only plain columns |
| `spanner_interleave_in` | A table name or a `Table` | `, INTERLEAVE IN parent` | `INTERLEAVE IN parent` |

## Vector index options { #vector-index-options }

Add `spanner_vector=True` to an `Index` whose first column is a `Vector`, and the dialect renders `CREATE VECTOR INDEX` on GoogleSQL and `CREATE INDEX ... USING scann` on PostgreSQL-dialect databases.

| Option | Value | Rendered as |
|---|---|---|
| `spanner_vector` | `True` | `CREATE VECTOR INDEX` |
| `spanner_distance_type` | Required: `"COSINE"`, `"EUCLIDEAN"` or `"DOT_PRODUCT"`, in any case | `distance_type = 'COSINE'` |
| `spanner_tree_depth` | `2` or `3` | `tree_depth = 2` |
| `spanner_num_leaves` | A positive `int` | `num_leaves = 10` |
| `spanner_num_branches` | A positive `int` fewer than `spanner_num_leaves`. Only with `spanner_tree_depth=3` | `num_branches = 100` |
| `spanner_disable_search` | `True` or `False` | `disable_search = true` |
| `spanner_storing` | Column names or columns to store in the index | `STORING (title)` |
| `spanner_null_filtered_columns` | Key or stored columns whose `NULL` rows the index leaves out | `AND genre IS NOT NULL` |

A vector index follows these rules, and the dialect raises `CompileError` when one fails:

- The first column is a `Vector` with a length. A migration names its columns without types, so `op.create_index` passes an untyped first column and Spanner checks it. Any other key column is a plain column: not an array, a vector or `JSON`.
- The index is not `UNIQUE`, not `spanner_null_filtered` and not interleaved.
- An index without `spanner_vector=True` that sets one of the options above, other than `spanner_storing`, raises `CompileError`.
- A nullable embedding gets `WHERE embedding IS NOT NULL`, which Spanner requires.

## Property graph options { #property-graph-options }

`PropertyGraph` takes two options, written as the `OPTIONS` of `CREATE PROPERTY GRAPH`:

| Argument | Option | Default |
|---|---|---|
| `validate_element_key_uniqueness` | `validate_element_key_uniqueness` | Spanner's, true |
| `allow_view_with_volatile_column` | `allow_view_with_volatile_column` | Spanner's, false |

Cloud Spanner reports the graph options: reflection puts them in `options` of the reflected graph, `from_reflected()` sets the ones that differ from the default, and autogenerate compares them with the defaults filled in. The emulator reports none. `OPTIONS` of labels and properties are rendered only on the default label and on properties, which Cloud Spanner accepts and the emulator rejects. See [Graph schema](../tutorial/graph-schema.md).

## Reflection { #reflection }

`MetaData.reflect()` and `Inspector.get_table_options()` return the three table options: `spanner_interleave_in`, `spanner_interleave_on_delete_cascade` (only when it is `True`) and `spanner_row_deletion_policy`. A policy comes back as `(column, days)`, and a policy in units other than days is left out.

To list the vector indexes of a table, use `get_vector_indexes()`. See [Vector indexes](../tutorial/vector-indexes.md#list-the-vector-indexes-of-a-table).
