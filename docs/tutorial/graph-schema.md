---
title: "Declare a Spanner Graph in Python"
description: "Declare a Spanner property graph in Python with PropertyGraph, NodeTable and EdgeTable, and let create_all() and drop_all() manage it."
---

# Graph schema

This page declares a property graph in Python and lets `create_all()` and `drop_all()` manage it:

```python title="docs_src/tutorial/graph_schema.py" hl_lines="54-82 87 101-108 122-129 133"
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
Labels: ['Account', 'Owns', 'Person']
Edge: Person -> Account
CREATE PROPERTY GRAPH FinGraphCopy NODE TABLES (Account KEY (id) LABEL Account PROPERTIES (id, nick), Person KEY (id) LABEL Person PROPERTIES (id, name, concat(name, ' <', email, '>') AS display)) EDGE TABLES (PersonOwnAccount KEY (id, account_id) SOURCE KEY (id) REFERENCES Person (id) DESTINATION KEY (account_id) REFERENCES Account (id) LABEL Owns PROPERTIES (since))
Graphs after drop_all: []
```

## Declare the graph { #declare-the-graph }

```python title="docs_src/tutorial/graph_schema.py"
--8<-- "tutorial/graph_schema.py:53:81"
```

- **`NodeTable(table)`** and **`EdgeTable(table, source=, destination=)`** take a `Table` or a table name. A `str` is always a name, never SQL.
- **`key=`** names the columns that identify an element. Without it, Spanner uses the primary key of the table. A view needs one.
- **`NodeReference(node, edge_columns=, node_columns=)`** says which node an edge starts from or ends at, through which columns. Without `node_columns`, Spanner uses the node's own key. `node` is the element name of the node: its alias, or its table name.
- **`labels=[GraphLabel(...)]`** gives an element labels, each with the properties it exposes. `DefaultLabel()` is the label named like the element. An element with no labels has its default label, with every column as a property. On Cloud Spanner the default label takes a description and synonyms, `DefaultLabel(description="People", synonyms=["human"])`, and a property takes a description when you wrap it, `Properties(Described("name", "The full name"))`; the emulator rejects both.
- **Properties** are `AllColumns(except_=[...])`, `NoProperties()` or `Properties("col", ..., name=expression)`. The expressions are SQLAlchemy expressions over the table's columns, rendered with their values inline, as an index expression is.
- **`dynamic_label=`** and **`dynamic_properties=`** name a `STRING` column that holds each row's label, and a `JSON` column that holds more properties. A table with a dynamic label must be the only node table (or the only edge table) of the graph: Spanner rejects the graph otherwise, and so does `PropertyGraph`. Dynamic properties have no such rule.
- **`validate_element_key_uniqueness=`** and **`allow_view_with_volatile_column=`** are the graph options of Spanner.

### Alias or label { #alias-or-label }

`alias="P"` names the *element*, which is what an edge refers to (`REFERENCES P`) and what lets one table back two elements. It is not what GQL matches: `(n:Label)` matches labels. With no label given, the default label is named like the element, so an alias changes it too.

## `create_all` and `drop_all` { #create-all-and-drop-all }

A graph is registered in the `MetaData` of its tables. `metadata.create_all()` creates the tables and then the graphs, in one DDL batch. `metadata.drop_all()` drops the graphs and then the tables:

```python title="docs_src/tutorial/graph_schema.py"
--8<-- "tutorial/graph_schema.py:132:133"
```

`create_all()` also creates a graph you add to models whose tables exist already: with `checkfirst` (the default) it looks up the tables that are not being created now, and creates the graph when they are all there and it does not exist yet. A graph that exists is looked up with one query, and no DDL is sent for it, so calling `create_all()` at every start-up starts no schema update. With `checkfirst=False` a graph is created only together with all its tables. Spanner has no `ALTER PROPERTY GRAPH`: to change a graph, run `CreatePropertyGraph(graph, or_replace=True)`.

`CreatePropertyGraph(graph, or_replace=, if_not_exists=)` and `DropPropertyGraph(graph, if_exists=)` run one statement with `connection.execute()`. `print(CreatePropertyGraph(graph).compile(dialect=SpannerDialect()))` shows the DDL.

## Dropping tables that a graph uses { #dropping-tables-that-a-graph-uses }

Cloud Spanner refuses to drop a table, rename it, or drop a column that a graph exposes. **The emulator aborts instead**, and takes every database in it down. So:

- Use `metadata.drop_all()`, which drops the graphs first, or run `DropPropertyGraph` yourself.
- A lone `table.drop()` of a table that a registered graph uses, and that graph exists, raises `InvalidRequestError` before any DDL is sent.
- Graphs created with DDL text are unknown to the metadata, so nothing guards their tables. Declare them.
- `ALL COLUMNS` is expanded when the graph is created, so a column added later is not exposed until `CREATE OR REPLACE`.

## Reflect a graph { #reflect-a-graph }

Spanner describes each graph as one JSON document in `INFORMATION_SCHEMA.PROPERTY_GRAPHS`. The dialect reads it and returns plain dicts (`ReflectedPropertyGraph`, a `TypedDict`), through methods of the dialect, called inside `run_sync` like `get_vector_indexes()`:

```python title="docs_src/tutorial/graph_schema.py"
--8<-- "tutorial/graph_schema.py:120:129"
```

| Method | Returns |
|---|---|
| `get_property_graph_names()` | The graph names, sorted. Graphs are not tables: `get_table_names()` does not list them. |
| `has_property_graph(name)` | Whether it exists; the case does not matter. |
| `get_property_graph(name)` | One `ReflectedPropertyGraph`, or `NoSuchPropertyGraphError` (a `NoSuchTableError`). |
| `get_property_graphs()` | Every graph, sorted by name. |

A PostgreSQL-dialect database has no graphs: the methods return nothing and send no query, and `get_property_graph()` raises `NoSuchPropertyGraphError`. Only the default schema is reflected.

What is in a reflected graph, and what is not:

- **Sorted lists.** Spanner returns elements, labels and properties in no stable order, so the parser sorts them: node and edge tables by table and labels, labels and properties by name. Keys and the columns of a node reference keep the order of the DDL, which is part of their meaning.
- **Aliases.** An element's `table` is its base table. Its `name` is what Spanner reports as the element's name: Cloud Spanner returns the alias, but emulator 1.5.60 returns the table, so there `AS alias` is not reported, and the alias survives only as the name an edge uses for a node (`source["node"]`) and as the name of a default label. When `name` differs from `table`, `from_reflected()` uses it as the alias.
- **Expanded `ALL COLUMNS`.** Every label lists its properties by name, and every property its SQL expression, as Spanner stores it.
- **Options.** Cloud Spanner puts the graph options (`validate_element_key_uniqueness`..., with the defaults filled in) and the label and property options in the document; the emulator does not. A reflected label has `options` (`description`, `synonyms`) and a reflected property has `options` (`description`) when the database reports them; values that are a string or an array of strings are decoded, any other form stays as the text Spanner reported. The graph options come back as a dict in `options` of the reflected graph (`validate_element_key_uniqueness`, `allow_view_with_volatile_column`, `preserve_dynamic_case`), `from_reflected()` sets the two that `PropertyGraph` takes when they are not Spanner's default, and autogenerate compares them with the defaults filled in on both sides. A database that reports none, as the emulator does, is compared as equal.

`PropertyGraph.from_reflected(reflected, metadata=None, *, name=None)` rebuilds a definition, for a `CREATE` that recreates the graph. The rebuilt graph means the same thing, but is written differently: every element has explicit labels and property lists, derived expressions are Spanner's own text, and an alias is the reported `name` when it differs from the table, and otherwise it is recovered from the edges' references and the labels. When two references cannot be matched to node tables with certainty it raises `ArgumentError` instead of guessing which node an edge ends at. Tables the `metadata` holds are used, and the others are named.

## Copy a graph to another `MetaData` { #copy-a-graph-to-another-metadata }

`MetaData` has no `to_metadata()`, and `Table.to_metadata()` copies one table only. Copy the tables, then the graph over them:

```python
for table in source.tables.values():
    table.to_metadata(target)
graph.to_metadata(target)
```

`property_graphs(metadata)` lists the graphs of a `MetaData`.

## Limits { #limits }

- Only GoogleSQL databases and the default schema. On a PostgreSQL-dialect database, compiling a graph statement raises `CompileError`, and so does `create_all()` for a `MetaData` that has graphs; `drop_all()` skips them, because no graph can exist there. Other dialects, SQLite in your unit tests for example, skip the graphs silently.
- `OPTIONS (description = ..., synonyms = ...)` goes on the default label and on properties only, because Cloud Spanner accepts it after `DEFAULT LABEL` and on a property, but not after `LABEL name`. The emulator rejects every form, so a graph with options cannot be created there. A label created with `LABEL name` has no options, and one reported with options is rebuilt as a plain label.
- Migrations are covered in [Migrations with Alembic](../advanced/alembic.md#property-graphs).
