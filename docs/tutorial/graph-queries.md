---
title: "Spanner Graph queries in Python with GQL and SQLAlchemy"
description: "Run Spanner Graph queries with GQL and GRAPH_TABLE from async SQLAlchemy in Python, with bound parameters and nodes and edges returned as JSON."
---

# Graph queries

This page queries a Spanner Graph with GQL and with `GRAPH_TABLE`, from SQLAlchemy:

```python title="docs_src/tutorial/graph_queries.py" hl_lines="82-87 94-96 102-103 108-113 125-132"
--8<-- "tutorial/graph_queries.py"
```

The script creates two node tables, one edge table and the property graph `FinGraph` over them with DDL text. It needs the emulator and `DATABASE_URL` from [First steps](first-steps.md). The graph is created with DDL text here, which keeps the focus on the queries; [Graph schema](graph-schema.md) declares it in Python instead.

## Run it { #run-it }

```bash
python docs_src/tutorial/graph_queries.py
```

```text
Accounts of person 1:
  10: ana-main
  11: ana-savings
Node: ['Person'] Bo
Accounts: 3
Joined with tables: [('Bo', 'bo-main')]
Main accounts: [('Ana', 'ana-main'), ('Bo', 'bo-main')]
```

## Write GQL with `gql()` { #write-gql-with-gql }

Pass the query as Spanner expects it, with `@name` parameters, and the values as keyword arguments:

```python title="docs_src/tutorial/graph_queries.py"
--8<-- "tutorial/graph_queries.py:81:91"
```

`gql()` returns a SQLAlchemy `text()` statement, so `Connection.execute()`, `Session.execute()`, `.bindparams()`, `.columns()` and `select(Model).from_statement()` take it as they take any text.

Plain `text()` cannot carry GQL. SQLAlchemy reads every `:word` as a bind parameter, and GQL is full of colons: `text("... (:Person)-[:Owns]->(a) ...")` fails with `A value is required for bind parameter 'Person'`. `gql()` finds the real parameters with a GoogleSQL lexer and escapes every other colon:

- A parameter is `@name` or ``@`name` `` in code. A parameter-like text inside a string, a raw string or a comment is never read, and neither are statement hints (`@{...}`) or system variables (`@@name`).
- The escaping covers colons inside literals and comments too, because SQLAlchemy would read `' :foo'` as a parameter.
- A colon that touches a parameter, `{id:@id}`, gets a space: Spanner receives `{id: @id}`. It is the only change to the text you wrote. `stmt.text` shows the escaped form SQLAlchemy reads, not the original.
- A parameter name must be plain letters, digits and underscores, or `gql()` raises `ArgumentError`.

Keyword values are typed by their Python type: `int`, `float`, `str`, `bool`, `bytes` and the date and time types. A `list` or a `dict` has no type of its own and keeps the type of its elements, so give a `FLOAT32` vector or a JSON value an explicit type:

```python
from sqlalchemy import bindparam
from aiospanner.sqlalchemy import Vector, gql

nearest = gql(
    "GRAPH FinGraph MATCH (p:Person) "
    "RETURN p.id AS id, COSINE_DISTANCE(p.embedding, @query) AS distance"
).bindparams(bindparam("query", [1.0, 0.0], type_=Vector(2)))
```

## Return nodes and edges as JSON { #return-nodes-and-edges-as-json }

Spanner cannot return a graph element as a column. Return `SAFE_TO_JSON(n)` and declare the column as `JSON`; it decodes to a `dict` on both backends:

```python title="docs_src/tutorial/graph_queries.py"
--8<-- "tutorial/graph_queries.py:93:99"
```

A node has `identifier`, `kind`, `labels` and `properties`; an edge adds `source_node_identifier` and `destination_node_identifier`; a path is a list of nodes and edges. Only the properties the graph declares for the element are there. `GraphNodeJSON`, `GraphEdgeJSON` and `GraphElementJSON` in `aiospanner.sqlalchemy` are the `TypedDict` types of these results.

## Quote names chosen at run time { #quote-names-chosen-at-run-time }

A parameter cannot stand in for a label, a property or a graph name. When one comes from your program, quote it with `quote_identifier()`, which always wraps the name in backticks and escapes anything that could end them:

```python title="docs_src/tutorial/graph_queries.py"
--8<-- "tutorial/graph_queries.py:101:105"
```

Never build GQL from text you did not write without quoting it, and never put a value in the text: bind it. [Use with coding agents](../agents.md) lists the rules.

## Join a graph with tables { #join-a-graph-with-tables }

`graph_table()` returns `GRAPH_TABLE(FinGraph MATCH ... RETURN ...) AS name`, a table-valued alias for a `FROM` clause. Declare one `column(name, type)` for each column the `RETURN` produces:

```python title="docs_src/tutorial/graph_queries.py"
--8<-- "tutorial/graph_queries.py:107:122"
```

Parameters of the body are bound with `.params()` on the enclosing `select()`, like any parameter, or in the body itself when it is a `gql()` statement with typed `bindparam()` objects. The graph name is quoted for you; pass `schema=` for a graph in a named schema.

## Run GQL without SQLAlchemy { #run-gql-without-sqlalchemy }

`Database.execute()` and the DB-API cursor send their text to Spanner as written, and Spanner reads `@name` as a parameter, so GQL runs on them as it is, with no `gql()` and no escaping:

```python title="docs_src/tutorial/graph_queries_driver.py" hl_lines="27-30 44 52"
--8<-- "tutorial/graph_queries_driver.py"
```

```bash
python docs_src/tutorial/graph_queries_driver.py
```

```text
Data API: ['id', 'nick'] [(10, 'ana-main'), (11, 'ana-savings')]
DB-API: ['id', 'nick'] [(10, 'ana-main'), (11, 'ana-savings')]
```

The values are plain Python, and `SAFE_TO_JSON(n)` comes back as a `dict` without declaring a type. Both run the query as a single read without locks. Bind every value with `@name`, and quote a name chosen at run time with `quote_identifier()`.

## Limits of GRAPH_TABLE { #limits-of-graph-table }

- **Return scalars.** `RETURN n` inside `GRAPH_TABLE` and `gt.n.name` outside it cannot be written with declared scalar columns, and the emulator rejects them. Cloud Spanner accepts them in plain SQL (`SELECT n.name FROM GRAPH_TABLE(g MATCH (n:Person) RETURN n)`), but not a bare `SELECT n`. Return the properties you need, or `SAFE_TO_JSON(n)`.
- **Filter in a CTE on the emulator.** Emulator 1.5.60 rejects a `WHERE` of the enclosing query on a column of `GRAPH_TABLE` (`Failed to find column`), but accepts the same predicate in a join condition, in the outer query of a CTE, and inside the `MATCH`. The last query of the script wraps the `GRAPH_TABLE` in a CTE; put the filter in the `MATCH` when you can. Cloud Spanner accepts the predicate in the enclosing query.
- **Sort outside the GQL.** The emulator ignores `ORDER BY` inside GQL; Cloud Spanner honors it. An `ORDER BY` of the enclosing SQL over `GRAPH_TABLE` works. GQL run directly returns rows in no guaranteed order there, so sort in Python or use `graph_table()`.

[ADR-0006](../decisions/0006-spanner-graph.md) records what the emulator accepts and rejects. Spanner Graph needs the Enterprise edition on Cloud Spanner and a GoogleSQL database: on a PostgreSQL-dialect database the server rejects the statements.
