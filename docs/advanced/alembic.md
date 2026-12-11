---
title: "Alembic migrations for Cloud Spanner"
description: "Run Alembic migrations on Cloud Spanner with an async env.py, on GoogleSQL and PostgreSQL-dialect databases, with autogenerate and Spanner Graph property graphs."
---

# Migrations with Alembic

aiospanner runs [Alembic](https://alembic.sqlalchemy.org/) migrations on GoogleSQL and PostgreSQL-dialect databases, with the native and the threaded backend. Alembic is synchronous, so the migration environment is Alembic's own async template: it opens an `AsyncEngine` and hands Alembic a synchronous connection with `run_sync`. The [example project](https://github.com/dammianhr/aiospanner/tree/main/examples/alembic) has every file of this page, and its tests run it on both backends and both dialects.

## Install { #install }

```bash
pip install "aiospanner[alembic]"
```

The extra installs `alembic>=1.18,<2`. The example's `env.py` also imports pydantic (`pip install pydantic`) to check `DATABASE_URL`; the library does not need it. Nothing else changes: when Alembic is installed, the dialect registers its Alembic implementation (`aiospanner.alembic.SpannerImpl`) as soon as SQLAlchemy resolves the URL. `env.py` needs no import of `aiospanner.alembic`. Import it yourself only to use Alembic's Python API with no engine.

## Set up a project { #set-up-a-project }

Create the project with Alembic's async template, then point it at the database:

```bash
alembic init -t async migrations
```

Set `sqlalchemy.url` in `alembic.ini` to the same URL you give `create_async_engine`:

```ini
sqlalchemy.url = spanner+aiospanner:///projects/<p>/instances/<i>/databases/<d>
```

Add `?dialect=postgresql` for a PostgreSQL-dialect database and `&backend=threaded` for the thread-pool backend. Set `target_metadata` in `env.py` to the `MetaData` of your models, and turn on `compare_type` and `compare_server_default` so that autogenerate notices a widened column or a changed default. The example's `env.py` also reads `DATABASE_URL`, which keeps the URL out of the file. A small pydantic `Settings` in `config.py` checks it, so a URL that is not a Spanner one stops the command with an error that names the variable:

```python title="examples/alembic/config.py"
--8<-- "examples/alembic/config.py"
```

`env.py` imports it and applies the value:

```python title="examples/alembic/env.py"
--8<-- "examples/alembic/env.py"
```

Authenticate as for any other use: [Application Default Credentials](cloud.md), or `SPANNER_EMULATOR_HOST` for the emulator.

## Write and run migrations { #write-and-run-migrations }

```bash
alembic revision --autogenerate -m "add albums"
alembic upgrade head
alembic downgrade -1
alembic upgrade head --sql      # print the DDL instead of running it
```

Autogenerate compares the metadata with the database and writes the operations that close the difference. Review what it writes, as with any dialect.

To run migrations from a program that already has an event loop, call the `alembic.command` functions in a thread. The `env.py` above starts its own loop with `asyncio.run`, which fails inside a running one:

```python
await asyncio.to_thread(command.upgrade, config, "head")
```

## What a migration can do { #what-a-migration-can-do }

| Operation | GoogleSQL | PostgreSQL |
|---|---|---|
| `create_table`, `drop_table`, `rename_table`, `add_column`, `drop_column` | Yes | Yes |
| `create_index`, `drop_index`, including `spanner_storing`, `spanner_null_filtered` and vector indexes | Yes | Yes |
| unique, foreign key and check constraints | Yes | Yes |
| `spanner_interleave_in` and `spanner_row_deletion_policy` in `create_table` | Yes | Yes |
| `alter_column` for nullability, type or default | Yes, in Spanner's syntax | Yes |
| `alter_column(new_column_name=...)` | `CommandError` | `CommandError` |
| `alter_column` to or from a `Computed` or `Identity` column | `CommandError` | Not checked |
| `create_primary_key`, `drop_constraint(type_="primary")` | `CommandError` | `CommandError` |
| comments on tables and columns | `CommandError` from `create_table_comment`, `alter_column(comment=...)` and the like; a `comment=` in `create_table` or `add_column` is ignored | The same |
| `batch_alter_table` that recreates a table | Not supported | Not supported |
| `create_property_graph`, `drop_property_graph`; `drop_table`, `drop_column` or a type change of something a [property graph](#property-graphs) uses | Yes; the last three raise `CommandError` while the graph exists | `CommandError` for the two operations |

The `CommandError` names the reason, and it is raised before any DDL is sent, so a refused migration changes nothing. Spanner can change only some column types in place, and the service says which when it rejects one: see [Make schema updates](https://cloud.google.com/spanner/docs/schema-updates).

### Alter a column { #alter-a-column }

GoogleSQL has no `SET NOT NULL` and no `TYPE` clause: one statement restates the column's type and nullability. The implementation renders it that way, and so it needs what the statement would otherwise drop. Pass `existing_type` when you change the nullability on GoogleSQL, and `existing_nullable` when you change the type on either dialect. Without it, `alter_column` raises `CommandError` and names the missing argument, because Spanner drops `NOT NULL` when a column changes type and the implementation sets it again only when it knows it was there.

```python
op.alter_column("singers", "name", existing_type=sa.String(100), nullable=False)
op.alter_column(
    "singers", "name", existing_type=sa.String(100), existing_nullable=False,
    type_=sa.String(200),
)
```

Spanner also drops the default of a column when its type changes. Pass `existing_server_default` and the implementation sets the default again; autogenerate passes it. Without it the default is gone after the migration.

A plain string default is read as a value of the column's type, because Spanner does not convert a string literal in a default: `server_default="0"` on an integer column is `DEFAULT (0)`, and `"true"` on a `Boolean` is `DEFAULT (TRUE)`. This applies to integer, float, numeric and boolean columns, in `create_table`, `add_column` and `alter_column` (the default follows the type the column ends with, so pass `existing_type` or `type_` to `alter_column`: without a type the string stays a string literal). A string that is not a value of that type, such as `"abc"` on an integer column, raises `CompileError`. For any other column type a string stays a string literal, and a SQL expression is written with `sa.text`: `server_default=sa.text("1 + 1")`. Autogenerate compares a string default as the DDL renders it, so it reports no difference for it.

### Rename a column { #rename-a-column }

Spanner cannot rename a column. Add the new column, copy the data, then drop the old one. Because the copy is DML, it runs between two DDL steps:

```python
op.add_column("singers", sa.Column("full_name", sa.String(100)))
op.execute("UPDATE singers SET full_name = name WHERE full_name IS NULL")
with op.get_context().autocommit_block():
    op.drop_column("singers", "name")
```

## DDL and DML in one migration { #ddl-and-dml-in-one-migration }

Spanner cannot apply DDL and DML in one transaction. aiospanner runs one transaction per migration, collects the DDL and applies it in one schema change when the transaction commits or when a statement that is not DDL follows. Inside Alembic the next statement is the write of the version row, so a migration's DDL is applied just before its revision is recorded. DML between two DDL steps splits them into separate schema changes. DDL that comes after DML in the same migration raises `ProgrammingError`: "Spanner cannot apply DDL and DML in one transaction; commit the DML before running DDL". Put the DDL that follows DML in an autocommit block. Alembic commits what came before the block and runs the block on its own:

```python title="examples/alembic/versions/0002_add_singer_country.py"
--8<-- "examples/alembic/versions/0002_add_singer_country.py"
```

Alternatively, split the migration in two. A migration that only changes the schema, or only the data, needs no block.

## When a migration fails { #when-a-migration-fails }

DDL is not atomic with the version row. If the process stops after Spanner applied the DDL and before Alembic wrote the revision, the schema is ahead of `alembic_version`, and the next `upgrade` tries the same DDL again and fails. Run `alembic stamp <revision>` to record the revision that the schema already has. To make a migration safe to run again, write its DDL with `if_exists` or `if_not_exists`, which `create_table`, `drop_table`, `add_column`, `create_index` and `drop_index` take. `drop_column` has no such option:

```python
op.drop_index("albums_by_title", table_name="albums", if_exists=True)
op.create_index("albums_by_title", "albums", ["title"], if_not_exists=True)
```

Spanner applies a schema change as a long-running operation, and Cloud Spanner can abort the first transaction after one. The DB-API retries that transaction once, whether the abort comes at a statement or at the commit of a migration that ran only DML.

## The version table { #the-version-table }

Spanner cannot update a primary key column, and Alembic updates `version_num` in place when a branch moves to its next revision. The version table therefore has a generated key:

| Column | Type |
|---|---|
| `row_id` | `STRING(36)`, primary key, default `GENERATE_UUID()` (`spanner.generate_uuid()` on PostgreSQL) |
| `version_num` | `STRING(32) NOT NULL`, unique |

Every head is one row, so branches and merges work as on any other database. `version_table_pk=False` is ignored, because every Spanner table needs a primary key.

An `alembic_version` table that another tool created with `version_num` as its primary key stays as it is, and the first `upgrade` that moves a revision fails, because Spanner cannot update that column. Read the current revision with `SELECT version_num FROM alembic_version`, drop the table, and run `alembic stamp <revision>`: Alembic creates the table in the shape above and records the revision.

## What autogenerate compares { #what-autogenerate-compares }

- Tables, columns, types, nullability, defaults, unique and foreign key constraints, and indexes. Alembic does not compare check constraints: a changed or dropped `CheckConstraint` needs a hand-written `op.create_check_constraint` or `op.drop_constraint`.
- The options of an index that change it: `spanner_storing`, `spanner_interleave_in` and, on GoogleSQL, `spanner_null_filtered`. A PostgreSQL database does not report whether an index is null-filtered, so that option is not compared there. A change is a drop and a create, and Spanner builds the new index in the background.
- Property graphs, as Spanner would report them: see [Property graphs](#property-graphs).
- Vector indexes by name. Autogenerate proposes a vector index that the metadata declares and the database lacks. Spanner does not report the options of a vector index, so a change of `spanner_distance_type` or the tree shape is not detected, and an index that the metadata no longer declares is not reported: drop it with `op.drop_index`.

It writes the table options, `spanner_interleave_in` and the row deletion policy, in a generated `create_table`, but does not compare them: Spanner cannot change the parent of an interleaved table in place.

A generated migration that uses a type of this package, such as `Vector` or `JSON`, imports it from `aiospanner.sqlalchemy`.

### Indexes and `drop_table` { #indexes-and-drop_table }

Spanner refuses to drop a table that still has indexes, and a unique constraint is an index. `op.drop_table` reads the indexes the table has and drops them first, so the downgrade that autogenerate writes works. In offline mode (`--sql`) there is no database to read: the migration drops its indexes before the table, and a unique constraint needs its own `op.drop_constraint` there.

## Property graphs { #property-graphs }

Importing `aiospanner.alembic` (the dialect does it for you) adds two operations, which take the objects of the [graph schema](../tutorial/graph-schema.md) with the tables given by name:

```python
op.create_property_graph(
    "FinGraph",
    node_tables=[NodeTable("Person", key=["id"], labels=[GraphLabel("Person", Properties("id", "name"))])],
    or_replace=True,
)
op.drop_property_graph("FinGraph", if_exists=True)
```

Spanner has no `ALTER PROPERTY GRAPH`: a change is `CREATE OR REPLACE`, which `or_replace=True` writes. `if_not_exists` and `or_replace` cannot be combined. On a PostgreSQL-dialect database both operations raise `CommandError`.

**Autogenerate** compares the `PropertyGraph` objects of `target_metadata` (a list of `MetaData` works too) with `INFORMATION_SCHEMA.PROPERTY_GRAPHS`. Both sides are reduced to what Spanner reports before they are compared: `ALL COLUMNS` is expanded, a missing key is the primary key, a missing label is the element's default label, and elements are matched by kind, table and labels, in no particular order. Aliases are not compared. The graph options (`validate_element_key_uniqueness`, `allow_view_with_volatile_column`), the description and synonyms of a default label and the description of a property are compared when the database reports them, as Cloud Spanner does; the emulator reports none, so it cannot show a difference.

| The graph is | Autogenerate writes |
|---|---|
| in the metadata and not in the database | `op.create_property_graph(...)`, after the table operations |
| in the database and not in the metadata | `op.drop_property_graph(...)`, before the table operations, unless `include_name` or `include_object` (`type_="property_graph"`) leave it out |
| in both and different, or an `ALL COLUMNS` table gained a column | `op.create_property_graph(..., or_replace=True)`, after the table operations; the downgrade replaces it with the previous definition |
| used by a table or column this upgrade drops, or whose type it changes | a drop before the table operations and a create after them (none when the metadata no longer has the graph), whatever the filters say |

A migration records a graph as it is *now*: every label lists its properties and every key and node column is written out, so a column added to a table later does not change what the migration does. A downgrade that has to recreate a graph rebuilds it from what Spanner reported ([`PropertyGraph.from_reflected()`](../tutorial/graph-schema.md#reflect-a-graph)); when the references of its edges cannot be matched to node tables, the upgrade is generated and the downgrade is a `raise NotImplementedError(...)` that says what to write by hand.

```python
op.create_property_graph(
    'FinGraph',
    node_tables=[
        NodeTable(
            'Person',
            key=['id'],
            labels=[GraphLabel('Person', Properties('id', 'name', shout=sa.literal_column("concat(name, '!')")))],
        ),
    ],
    or_replace=True,
)
```

A derived property is written as `sa.literal_column()` with the SQL Spanner reports. Spanner returns an expression as it was written, so the comparison ignores case and spaces outside string literals and the brackets around the whole expression, and nothing more: a rewritten expression that means the same still shows as a change.

**What the guards do.** Cloud Spanner rejects `DROP TABLE`, `DROP COLUMN` and a type change of something a graph uses, and the emulator aborts and loses every database. `op.drop_table`, `op.drop_column` and `op.alter_column(type_=...)` read the graphs of the database first (once per migration, and again after the migration creates or drops a graph, because every query sends the DDL buffered so far as a schema update of its own) and raise `CommandError` before any DDL, naming the graphs and the `op.drop_property_graph` that fixes it. A column that no graph exposes can be dropped. Offline mode (`--sql`) cannot read the database, so it cannot check: put `op.drop_property_graph` before the table operation yourself.

**Limits.**

- Only the default schema and GoogleSQL databases.
- `PROPERTY_GRAPHS` is filtered by the database role: under a role that cannot see a graph, autogenerate proposes to create it and `CREATE` fails because it exists. Run autogenerate with a role that can read the schema.
- A Cloud Spanner run confirmed reflection and autogenerate for the forms of the contract tests. A graph that uses other forms may differ in how an expression is written, so a proposed `or_replace` that changes nothing is possible. Check the generated migration.

## Related { #related }

- [Apply schema changes](../how-to/schema-changes.md)
- [Schema options](../reference/schema-options.md)
- [PostgreSQL-dialect databases](postgresql.md)
- [Graph schema](../tutorial/graph-schema.md)
- [Limits and unsupported features](limitations.md)
- [ADR-0004: Alembic](../decisions/0004-alembic.md)
