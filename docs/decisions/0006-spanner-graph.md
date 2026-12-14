---
description: "ADR-0006: how aiospanner supports Spanner Graph through GQL text, SQLAlchemy schema objects and Alembic operations."
---

# ADR-0006: Spanner Graph through GQL text, SQLAlchemy schema objects and Alembic operations

## Status

Accepted. The last pull request of [issue #96](https://github.com/dammianhr/aiospanner/issues/96) built the Alembic part. A run on Cloud Spanner then confirmed the metadata JSON for the forms of the contract tests; see [Checked on Cloud Spanner](#checked-on-cloud-spanner).

## Date

2026-12-10

## Context

aiospanner has no Spanner Graph support. Some of it works by accident, because `GRAPH g MATCH ...` is classified as a query and `CREATE/DROP PROPERTY GRAPH` as DDL, and `JSON` results already decode to `dict` and `list`. The rest fails: `text()` reads the colon of `(:Person)` as a bind, a graph blocks `DROP TABLE` on Cloud, and neither reflection nor Alembic knows graphs. The proposal is tracked in issue #96.

The behavior below was checked on emulator 1.5.60 with `google-cloud-spanner` 3.72.2, SQLAlchemy 2.1.10 and Alembic 1.20.1, on both backends (the results were the same), and is pinned in `tests/integration/test_graph_contract.py`. The reference documentation was used where the emulator could not answer. A later run on Cloud Spanner is recorded in [Checked on Cloud Spanner](#checked-on-cloud-spanner), and it changes some of the results below.

### DDL

| Check | Result |
|---|---|
| `NODE TABLES`/`EDGE TABLES`, `KEY`, `AS alias`, `LABEL` (several per element), `DEFAULT LABEL`, `PROPERTIES (...)`, `PROPERTIES ALL COLUMNS [EXCEPT]`, `NO PROPERTIES`, expressions in `PROPERTIES`, `DYNAMIC LABEL`, `DYNAMIC PROPERTIES`, graph `OPTIONS`, `IF NOT EXISTS`, `OR REPLACE`, reserved words in backticks, a reference without node columns, one table behind two aliased elements, a view with `KEY` | Accepted |
| `OR REPLACE` with `IF NOT EXISTS` | `ProgrammingError`: cannot be used with other existence modifiers |
| One table twice without an alias; a graph named like a table; a graph that exists; `DROP` of a missing graph | `ProgrammingError` |
| `OPTIONS` on a label or a property | `ProgrammingError`. The reference documents `description` and `synonyms`; the emulator does not parse them, and Cloud Spanner accepts them only after `DEFAULT LABEL` and on a property |
| A graph in a named schema | `NotSupportedError` (501): `GetPropertyGraph is not implemented yet` |
| A view as an element without `KEY` | `ProgrammingError`: keys must be explicitly defined |
| PostgreSQL-dialect database | `CREATE PROPERTY GRAPH` is a syntax error and `information_schema.property_graphs` does not exist |
| `CREATE TABLE` and `CREATE PROPERTY GRAPH` in one `update_ddl` batch; `DROP PROPERTY GRAPH` and `DROP TABLE` in one batch | Both accepted, so the hooks need no `flush_ddl` between them |
| `ADD COLUMN` on a table behind an `ALL COLUMNS` element | The graph does not expose the column (`Property b is not exposed`) until `CREATE OR REPLACE`. `ALL COLUMNS` is expanded when the graph is defined |

### Statements that depend on a graph

| Statement, with a graph that uses the table or column | Emulator 1.5.60 |
|---|---|
| `DROP TABLE` of a node or edge table | **The process aborts** (`CHECK` failure `Data source table not found in catalog`), the client waits forever and every database on that emulator is lost |
| `RENAME TABLE` of such a table | Same abort |
| `DROP COLUMN` of a column the graph exposes (explicit or through `ALL COLUMNS`) | Aborts (`Failed to analyze property definition expression`) |
| `DROP COLUMN` of a column no graph exposes; `ALTER COLUMN` to a longer `STRING` | Accepted |
| `ALTER COLUMN` to another type | `ProgrammingError`, the usual `Cannot change type of column`, which is not graph specific |

The reference says Spanner blocks schema changes that break a graph dependency, such as dropping a table or a column a graph uses; it names no rename. None of that was checked on Cloud, so the exception those statements raise there is unknown. The emulator cannot answer it, because it dies instead of failing. Two consequences: aiospanner must never send them while a graph uses the object, and no test can send them to the emulator. The tests that touch graphs drop the graph before its tables. The abort is an emulator bug, reported as [cloud-spanner-emulator#429](https://github.com/GoogleCloudPlatform/cloud-spanner-emulator/issues/429); a fix would let the contract tests send the blocked statements and record the error.

### Reflection: `INFORMATION_SCHEMA.PROPERTY_GRAPHS`

- The columns are `PROPERTY_GRAPH_CATALOG`, `PROPERTY_GRAPH_SCHEMA` (empty for the default schema), `PROPERTY_GRAPH_NAME` and `PROPERTY_GRAPH_METADATA_JSON`. The last one has type `JSON` and arrives as a `dict` on both backends. Graphs are not listed in `INFORMATION_SCHEMA.TABLES`, so table reflection never sees them.
- The metadata keeps the keys of the reference (`nodeTables`, `edgeTables`, `labels`, `propertyDeclarations`, and per element `name`, `baseTableName`, `keyColumns`, `kind`, `labelNames`, `propertyDefinitions`, `dynamicLabelExpr`, `dynamicPropertyExpr`, `sourceNodeTable`, `destinationNodeTable`) and has no field for graph options, so they cannot be reflected. A real graph, recorded as it is, is in `tests/fixtures/property_graphs.json`.
- **The alias is not an element name.** `name` is the table. For `Person AS P`, the alias shows only as `nodeTableName` in the references of the edges and, for `DEFAULT LABEL`, as the label. Two elements of one table both have the table's name, and only their labels tell them apart. Elements therefore cannot be matched by name: match them by kind, table and labels. Cloud Spanner reports the alias as `name`.
- `NO PROPERTIES` leaves out `propertyDefinitions`, `propertyDeclarations` and the `propertyDeclarationNames` of the label. A parser has to accept missing keys.
- `ALL COLUMNS` comes back expanded. Expressions come back as written, without the `AS name`: `CONCAT(name, '!')`, `age + 1`.
- The order of `nodeTables`, `edgeTables`, `labels`, `propertyDeclarations`, `propertyDefinitions`, `labelNames` and of the property names of a label changes between runs. `keyColumns` and the column lists of a reference keep the order of the DDL. A comparison has to ignore the first kind of order and respect the second.

### GQL on the emulator

- `Database.execute` runs GQL unchanged, with native `@name` parameters, a leading `@{hint}`, quantified paths, `ANY SHORTEST`, and also inside a read-write transaction. The result types are the ones the query declares.
- A graph element cannot be returned: `ProgrammingError` `Returning graph-typed column is not supported`. `SAFE_TO_JSON(n)` returns a `dict` with `identifier`, `kind`, `labels` and `properties`; an edge adds `source_node_identifier` and `destination_node_identifier`; `SAFE_TO_JSON(path)` returns a `list` of nodes and edges. Only the declared `PROPERTIES` appear. `LABELS(n)` is a `list` of `str`, `PATH_LENGTH` an `int`, and `ELEMENT_ID(n)` equals the `identifier` of the JSON.
- `GRAPH_TABLE(g MATCH ... RETURN ...)` joins with tables, takes parameters, needs no alias and works in a CTE. The reference allows `RETURN n` inside it; the emulator rejects it with the same error as above. Cloud Spanner accepts it, and the enclosing query selects `n.name`, `gt.n.name` with an alias and `WHERE n.kind = ...`; only a bare `SELECT n` fails (`Returning expressions of type GRAPH_ELEMENT is not allowed`), so `SAFE_TO_JSON(n)` is the way to select the whole element.
- **The emulator rejects a `WHERE` of the enclosing query on a column of `GRAPH_TABLE`**: `Failed to find column: $graph_table.name`, with or without an alias and also through a subquery. The same predicate works in a join condition, in the outer query of a CTE, and inside the `MATCH`, so filters go there. The cause looks like a predicate pushdown into `GRAPH_TABLE`. Cloud Spanner accepts the predicate.
- GQL is not a subquery (`Syntax error`).
- **The emulator does not honor `ORDER BY` inside GQL**: rows come back in an arbitrary order, with `ASC`, `DESC` and `NEXT`. An `ORDER BY` of the enclosing SQL query over `GRAPH_TABLE` works. Cloud Spanner honors it. Tests sort in SQL or in Python.
- Graph algorithms (preview) are Cloud-only; see "Checked on Cloud Spanner" for how they run. `classify()` routes an `EXPORT DATA` statement as a query, like any GQL.

### Through SQLAlchemy

- `text("GRAPH g MATCH (:Person)...")` fails with `A value is required for bind parameter 'Person'`: the statement sent contains `@Person`. `(p:Person)` is safe only because a word character precedes the colon.
- Escaped as `\:`, the same text runs and returns rows. A colon that touches a parameter, `{id\::id}`, is neither bound nor unescaped: Spanner answers `Syntax error: Expected ":" but got "\"`. A literal such as `' :foo'` is read as a bind when its colon is not escaped.
- **A typed bind of a `text()` is sent with an inferred type.** `bindparam("j", type_=JSON)` reaches Spanner as `STRING` (`JSON_TYPE(@j)` rejects it), and a `Vector(2)` bind as `ARRAY<FLOAT64>` (`COSINE_DISTANCE(FLOAT32 column, @v)` rejects it). Invariant 10 of `ARCHITECTURE.md` describes this; GQL that compares an embedding is where it bites.

### Checked on Cloud Spanner

The same contract was run against a Cloud Spanner Enterprise instance. What matched the emulator is not repeated; what differs:

- **The alias is the element `name`.** `Person AS P` reports `name` `P`, and one table behind two aliased elements reports `A1` and `A2`. The emulator reports the table. `from_reflected()` uses a reported `name` as the alias, and a graph rebuilt from reflection and reflected again gives the same description.
- **The metadata carries options.** `options` lists the graph options with the defaults filled in (`validate_element_key_uniqueness`, `allow_view_with_volatile_column`, `preserve_dynamic_case`); labels carry `options` (`description`, `synonyms`) and property definitions carry `options` (`description`).
- **`OPTIONS` grammar.** Accepted after `DEFAULT LABEL ... OPTIONS (...)` and after a property; a syntax error after `LABEL name`, before or after `PROPERTIES` and without it. `DefaultLabel(description=, synonyms=)` and `Described` render the accepted forms; reflection decodes the options of the metadata, and the signature of a graph compares `description` and `synonyms` of a label and `description` of a property.
- **Statements a graph blocks fail with `ProgrammingError`** that lists the dependent graphs, where the emulator aborts: `DROP TABLE`, `DROP COLUMN` of an exposed column and `RENAME TABLE`.
- **`INFORMATION_SCHEMA` needs a single-use read.** A query in a read-write transaction fails with `Unsupported concurrency mode in query using INFORMATION_SCHEMA`; the emulator accepts it.
- **GQL.** A `WHERE` of the enclosing query on a column of `GRAPH_TABLE` works, and `ORDER BY` inside GQL is honored. `SAFE_TO_JSON` of a node adds `element_definition_name`.
- **Cost.** The first `CREATE PROPERTY GRAPH` of a new database took 49 to 59 seconds in two runs; the following ones about five.
- **`RETURN n` in `GRAPH_TABLE`.** Accepted; the earlier probe selected the element outside the query with a bare `SELECT n`, which Cloud rejects as the reference says.
- **Graph algorithms.** `EXPORT DATA OPTIONS (format = "CLOUD_SPANNER", table = ..., write_mode = ...) AS GRAPH g CALL PageRank(...) YIELD ... RETURN ...` writes the result into a table; `WeaklyConnectedComponents` works the same way. The edge table must be interleaved in its source node table and carry a foreign key to its destination (without it: `Graph algorithm queries only support certain shapes`). Without `EXPORT DATA` the call fails, and `EXPORT DATA` fails in a read-write transaction (`EXPORT DATA can not be used in the context of a write transaction`). That includes the default SQLAlchemy connection, which is a read-write transaction: run it through `Database.execute()` or on a connection with `read_only=True` or `isolation_level="AUTOCOMMIT"`. A read-only snapshot taken before the export does not see its result. The caller needs `spanner.databases.runGraphAlgorithms`.
- **Views as elements.** `NodeTable(view, key=[...])` renders `AccountView KEY (id)`, and reflection and autogenerate agree with it. A view without `KEY` fails (`graph element table keys must be explicitly defined`); a view whose key Cloud cannot prove unique (a join) raises `IntegrityError` unless the graph sets `validate_element_key_uniqueness=False`; a view cannot be dropped while a graph uses it. Algorithms do not run on elements based on a view.
- **Named schemas.** Cloud accepts `CREATE PROPERTY GRAPH sch.g` over tables of several schemas, and `INFORMATION_SCHEMA.PROPERTY_GRAPHS` reports `PROPERTY_GRAPH_SCHEMA` and a `baseTableName` with the schema prefix (`sch1.Owns`). The library still refuses a table of a named schema, and reflection reads the default schema only, so a graph in another schema never reaches autogenerate. The emulator rejects them.
- **Fine-grained access control.** A role with `SELECT` on the input tables runs `GRAPH` and `GRAPH_TABLE` queries; without it the query fails with `PermissionDenied`. `GRANT SELECT ON PROPERTY GRAPH` is a syntax error: a graph has no privilege of its own. Through `INFORMATION_SCHEMA` a role sees no graph unless it holds `spanner_info_reader`, so reflection under such a role lists none and autogenerate proposes `add_property_graph` for a graph that exists.
- **Still not verified.** Graph algorithms with `Path` outputs and Cloud Storage as the destination, and the preview's other algorithms.

## Decision

The design is the one in issue #96. Each part is built and its tests pass on the emulator.

1. **GQL stays text.** `gql(text, /, **params)` returns a plain `text()` in which the lexer escapes every colon that is not a parameter marker, in code, literals and comments, turns `@name` into `:name`, and puts a space where a colon would touch a parameter. `graph_table()` is `func.GRAPH_TABLE(...).table_valued(...).alias(...)`. Neither relies on a SQLAlchemy internal. There is no Python DSL for `MATCH`, and no wrappers for graph functions, which are only valid inside GQL text.
2. **Declared types for `text()` binds** go in a pull request of their own, before `gql()`: `SpannerExecutionContext` passes the types of typed binds through `setinputsizes`. It overrides a private SQLAlchemy method (`_prepare_set_input_sizes`), as `_deliver_insertmanyvalues_batches` already does.
3. **Schema.** Immutable definitions (`PropertyGraph`, `NodeTable`, `EdgeTable`, ...) registered in `metadata.info`, `CreatePropertyGraph` and `DropPropertyGraph` DDL constructs that reject PostgreSQL, and `MetaData` hooks: create after the tables, drop before them, and never drop a graph because a table is dropped on its own. `OPTIONS` are rendered after `DEFAULT LABEL` and on properties, where Cloud Spanner accepts them (the emulator rejects every form); it rejects `LABEL name OPTIONS`, so a label other than the default one carries none.
4. **Reflection** reads `PROPERTY_GRAPHS` for the default schema, parses the JSON with the quirks above, and returns nothing on PostgreSQL. Aliases are recovered as described below. The graph options are reflected when the database reports them (Cloud Spanner does, the emulator does not), and the comparison in step 5 fills in the defaults on both sides; a signature that has none matches any, so the emulator never reports a difference no migration can remove. `PropertyGraph.from_reflected()` writes every element with explicit labels and property lists, recovers an alias from the names the edges use for their nodes, and refuses to guess when they cannot be matched to node tables: a wrong guess would point an edge at the wrong node. A rebuilt graph is checked on the emulator by creating it under another name and reflecting it again: the two descriptions are equal.
5. **Alembic.** `create_property_graph` and `drop_property_graph` operations, a schema-level comparator that matches elements by kind, table and labels and ignores list order, `CREATE OR REPLACE` when a graph changes or an `ALL COLUMNS` table gains a column, and `CommandError` guards in `drop_table`, `drop_column` and `alter_column`. The guards also keep the emulator alive. Both sides of a comparison are reduced to one *signature* (kind, table, key, labels, properties with their expressions, dynamic columns, the nodes an edge connects; names compared without regard to case, expressions without regard to case and spaces outside string literals). A graph the upgrade touches is dropped before the table operations and created after them; a graph only in the database follows `include_name` and `include_object`, unless the upgrade touches it. A migration records every label and property explicitly, so a column added later does not change what it did; the downgrade of a replace or a drop rebuilds the old graph with `from_reflected()`, and when that cannot be done generating it fails. The columns a graph uses are read from the expanded reflection by name, which errs on the side of "used". Derived expressions are written as `sa.literal_column()` instead of `sa.text()`, because a property is a column expression. A review of the implementation added: the guards read the graphs once per migration and again after a statement that names a property graph; `create_all()` asks `has_property_graph()` and sends no DDL for a graph that exists; a dynamic-label table must be the only table of its kind (documented, and pinned on the emulator, which says "Cannot define more than one node table when using dynamic labels"); when a graph cannot be rebuilt the downgrade is a `raise NotImplementedError` and the upgrade is still generated; graph names and element names ignore case; the reflected element `name` is kept, because the reference describes it as the element's name (the alias) while the emulator returns the table. The Cloud run confirmed that last point.
6. **Order of the pull requests:** this record and its tests, declared bind types, queries, schema, reflection, Alembic. Reflection and autogenerate were documented as provisional until a run on Cloud confirmed the metadata JSON, which it did for the forms of the contract tests.

## Alternatives considered

- **A `TextClause` subclass with its own visitor, and a custom traversal for `graph_table()`.** Rejected: the escaped `text()` compiles to the same SQL on the public API.
- **A Python DSL for `MATCH` patterns.** Left for later; it can sit on top of `gql()`.
- **Dropping graphs automatically before `DROP TABLE`.** Rejected: a graph spans tables, and a silent drop breaks the queries on the others.
- **Matching elements by name in the comparison.** Impossible on the emulator, which does not report the alias. Cloud Spanner reports it as the element `name`, but elements are matched by kind, table and labels so that both report the same.
- **Testing the blocked statements on the emulator.** Impossible: they abort the process.

## Consequences

- The contract tests fail when an emulator upgrade changes any behavior above, and tell which part of the design to revisit. The three emulator differences (label `OPTIONS`, named schemas, `RETURN n` in `GRAPH_TABLE`) are pinned as differences, so they flip when the emulator catches up; `tests/cloud/test_cloud_graph_features.py` pins the Cloud side of what is listed above.
- Anyone who runs their own tests against the emulator must drop a graph before the tables it uses, or lose the emulator. The guards of `SpannerImpl` check this in migrations: they read the graphs once per migration, and again only after a statement that names a property graph.
- The guard tests ran first on a scratch emulator, because a bug in a guard would have aborted the shared one.
- Graph support is GoogleSQL only and needs the Enterprise edition on Cloud.
