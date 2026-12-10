# Graph schema

This page declares a property graph in Python and lets `create_all()` and `drop_all()` manage it:

```python title="docs_src/tutorial/graph_schema.py" hl_lines="54-82 87 101-108 121-122"
--8<-- "tutorial/graph_schema.py"
```

The models are ordinary tables. `PropertyGraph` says which of them are nodes and which are edges, and what each one exposes to GQL. The script needs the emulator and `DATABASE_URL` from [First steps](first-steps.md); queries are in [Graph queries](graph-queries.md).

## Run it { #run-it }

```bash
python docs_src/tutorial/graph_schema.py
```

```text
CREATE PROPERTY GRAPH FinGraph NODE TABLES (Person LABEL Person PROPERTIES (id, name, concat(name, ' <', email, '>') AS display), Account LABEL Account) EDGE TABLES (PersonOwnAccount KEY (id, account_id) SOURCE KEY (id) REFERENCES Person (id) DESTINATION KEY (account_id) REFERENCES Account LABEL Owns PROPERTIES (since))
Owners: [('Ana <ana@example.com>', 'main', 2020)]
Tables: ['Account', 'Person', 'PersonOwnAccount']
Graphs: ['FinGraph']
Graphs after drop_all: []
```

## Declare the graph { #declare-the-graph }

```python title="docs_src/tutorial/graph_schema.py"
--8<-- "tutorial/graph_schema.py:54:82"
```

- **`NodeTable(table)`** and **`EdgeTable(table, source=, destination=)`** take a `Table` or a table name. A `str` is always a name, never SQL.
- **`key=`** names the columns that identify an element. Without it, Spanner uses the primary key of the table. A view needs one.
- **`NodeReference(node, edge_columns=, node_columns=)`** says which node an edge starts from or ends at, through which columns. Without `node_columns`, Spanner uses the node's own key. `node` is the element name of the node: its alias, or its table name.
- **`labels=[GraphLabel(...)]`** gives an element labels, each with the properties it exposes. `DefaultLabel()` is the label named like the element. An element with no labels has its default label, with every column as a property.
- **Properties** are `AllColumns(except_=[...])`, `NoProperties()` or `Properties("col", ..., name=expression)`. The expressions are SQLAlchemy expressions over the table's columns, rendered with their values inline, as an index expression is.
- **`dynamic_label=`** and **`dynamic_properties=`** name a `STRING` column that holds each row's label, and a `JSON` column that holds more properties. At most one node table, and one edge table, has a dynamic label.
- **`validate_element_key_uniqueness=`** and **`allow_view_with_volatile_column=`** are the graph options of Spanner.

### Alias or label { #alias-or-label }

`alias="P"` names the *element*, which is what an edge refers to (`REFERENCES P`) and what lets one table back two elements. It is not what GQL matches: `(n:Label)` matches labels. With no label given, the default label is named like the element, so an alias changes it too.

## `create_all` and `drop_all` { #create-all-and-drop-all }

A graph is registered in the `MetaData` of its tables. `metadata.create_all()` creates the tables and then the graphs, in one DDL batch. `metadata.drop_all()` drops the graphs and then the tables:

```python title="docs_src/tutorial/graph_schema.py"
--8<-- "tutorial/graph_schema.py:121:122"
```

`create_all()` also creates a graph you add to models whose tables exist already: with `checkfirst` (the default) it looks up the tables that are not being created now, and creates the graph with `IF NOT EXISTS` when they are all there. That costs one extra DDL batch. With `checkfirst=False` a graph is created only together with all its tables. A second `create_all()` leaves existing graphs alone. Spanner has no `ALTER PROPERTY GRAPH`: to change a graph, run `CreatePropertyGraph(graph, or_replace=True)`.

`CreatePropertyGraph(graph, or_replace=, if_not_exists=)` and `DropPropertyGraph(graph, if_exists=)` run one statement with `connection.execute()`. `print(CreatePropertyGraph(graph).compile(dialect=SpannerDialect()))` shows the DDL.

## Dropping tables that a graph uses { #dropping-tables-that-a-graph-uses }

Cloud Spanner refuses to drop a table, rename it, or drop a column that a graph exposes. **The emulator aborts instead**, and takes every database in it down. So:

- Use `metadata.drop_all()`, which drops the graphs first, or run `DropPropertyGraph` yourself.
- A lone `table.drop()` of a table that a registered graph uses, and that graph exists, raises `InvalidRequestError` before any DDL is sent.
- Graphs created with DDL text are unknown to the metadata, so nothing guards their tables. Declare them.
- `ALL COLUMNS` is expanded when the graph is created, so a column added later is not exposed until `CREATE OR REPLACE`.

## Copy a graph to another `MetaData` { #copy-a-graph-to-another-metadata }

`MetaData` has no `to_metadata()`, and `Table.to_metadata()` copies one table only. Copy the tables, then the graph over them:

```python
for table in source.tables.values():
    table.to_metadata(target)
graph.to_metadata(target)
```

`property_graphs(metadata)` lists the graphs of a `MetaData`.

## Limits { #limits }

- Only GoogleSQL databases and the default schema. On a PostgreSQL-dialect database, compiling a graph statement raises `CompileError`, and so does `create_all()` for a `MetaData` that has graphs. Other dialects, SQLite in your unit tests for example, skip the graphs silently.
- `OPTIONS (description = ..., synonyms = ...)` on labels and properties is not supported yet: emulator 1.5.60 rejects it, and Cloud was not checked.
- Reflecting graphs and migrating them with Alembic come later.
