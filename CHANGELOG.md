# Changelog

All notable changes to this project are documented in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- The documentation site's not-found page carries `noindex`, so search engines do not index `/404.html`, which GitHub Pages also serves with status 200.
- CI tests pull requests into `develop` on Python 3.11 and 3.14 only; the pushes to `develop` and `main` and the pull requests into `main` still test 3.11 to 3.14. The uv cache of CI is saved only by the pushes to `develop` and `main`, and pull requests restore it. A new `All tests` check passes when every test job of the matrix does. No change to the library code.

## [0.3.2] - 2026-12-15

Documentation and test infrastructure only: the project status is called alpha everywhere, the documentation pages get their own descriptions and shorter titles, and the tests run on emulator 1.5.61. No change to the library code.

### Changed

- The README links to SQLAlchemy's list of external dialects, which now includes aiospanner.
- The README, the documentation and `SECURITY.md` call the project's status alpha, as its PyPI classifier does, instead of experimental. Only the asyncio client of `google-cloud-spanner` is still described as experimental, as Google marks it.
- The tests, CI and `docker/compose.yml` use Spanner emulator 1.5.61, and the Versions and compatibility page says so. The whole suite passes on it, on both backends and both dialects.
- Every page of the documentation site has its own meta description, and the pages that shared a title or had a one-word title (the DB-API and errors pages in Advanced and Reference, and several Reference pages, Features and Security) now have distinct titles that name their topic. The Vector search tutorial description fits in 160 characters.
- The titles of the home page and ten other pages of the documentation site are shorter, so a search result does not cut them: each fits in 60 characters.
- The documentation site names itself after the latest release tag instead of the `version` in `pyproject.toml`, so a manual deploy of the site from `main` after a release no longer shows the next development version.

## [0.3.1] - 2026-12-11

The package and the documentation are easier to find: they name vector search and Spanner Graph, and the site gets search and social metadata. No change to the library code.

### Added

- A how-to recipe, Semantic search and RAG retrieval, with a tested script that stores text embeddings in a `Vector` column and retrieves the closest chunks of one tenant, and a reading path for Spanner Graph in the Learn section.
- Search and social metadata for the documentation site: a description and a search-oriented title on the main pages, titles without the version, Open Graph and Twitter tags with a social card, schema.org data on the home page and a `robots.txt` that points to the sitemap.

### Changed

- The package description, the keywords, the project links and the README now name vector search and Spanner Graph, and the README shows badges and one example of each. The site description and `llms.txt` mention Spanner Graph.

## [0.3.0] - 2026-12-11

Spanner Graph support: GQL queries, property graph schema objects, reflection and Alembic migrations, checked on the emulator and on a Cloud Spanner Enterprise instance.

### Added

- Alembic support for Spanner Graph property graphs. `op.create_property_graph()` (with `or_replace` and `if_not_exists`) and `op.drop_property_graph()` take the objects of the graph schema; autogenerate compares the `PropertyGraph` objects of `target_metadata` with the database as Spanner reports them (`ALL COLUMNS` expanded, default keys and labels filled in, elements matched by kind, table and labels), creates a missing graph after the table operations, drops a graph the metadata lacks before them (following `include_name` and `include_object` with `type_="property_graph"`), replaces a changed one with `CREATE OR REPLACE` whose downgrade restores the previous definition, and drops and recreates a graph around a table or column the upgrade drops or retypes. A migration records every label and property explicitly. `op.drop_table`, `op.drop_column` and `op.alter_column(type_=...)` raise `CommandError` before any DDL when a graph uses the table or column: Cloud Spanner rejects the statement and the emulator aborts. GoogleSQL only; the operations raise `CommandError` on PostgreSQL. See Migrations with Alembic and ADR-0006, which is now Accepted.
- Reflection of Spanner Graph property graphs. `get_property_graph_names()`, `has_property_graph()`, `get_property_graph()` and `get_property_graphs()` on the dialect read `INFORMATION_SCHEMA.PROPERTY_GRAPHS` (default schema, GoogleSQL) and return `ReflectedPropertyGraph` dicts: node and edge tables with their base table, key, labels, properties and expressions, dynamic columns and node references, plus labels and property types, sorted so two reads compare equal. The emulator reports neither aliases nor options (Cloud Spanner reports both) and returns every list in no stable order; `parse_property_graph()` absorbs the differences. `PropertyGraph.from_reflected()` rebuilds a definition, using a reported element `name` as the alias or else recovering it from the edges' references and the labels, and raises `ArgumentError` when it cannot match the references to node tables. PostgreSQL-dialect databases reflect no graphs. See Graph schema in the tutorial and ADR-0006.
- Spanner Graph schema in `aiospanner.sqlalchemy`: `PropertyGraph`, `NodeTable`, `EdgeTable`, `NodeReference`, `GraphLabel`, `DefaultLabel`, `AllColumns`, `NoProperties` and `Properties` declare a property graph over the tables of a `MetaData`, and `CreatePropertyGraph` and `DropPropertyGraph` are its DDL. `create_all()` creates a graph after its tables (also when the tables exist already, with `IF NOT EXISTS`), `drop_all()` drops it before them, and a lone `table.drop()` of a table that an existing registered graph uses raises `InvalidRequestError` instead of sending a `DROP TABLE` that Cloud Spanner rejects and the emulator aborts on. `PropertyGraph.to_metadata()` copies a graph to another `MetaData`, `property_graphs()` lists them, and `graph_table()` accepts a `PropertyGraph`. PostgreSQL-dialect databases raise `CompileError`; other dialects skip the graphs. See Graph schema in the tutorial and ADR-0006.
- Spanner Graph queries: `gql()`, `graph_table()` and `quote_identifier()` in `aiospanner.sqlalchemy`, and the `GraphNodeJSON`, `GraphEdgeJSON` and `GraphElementJSON` types of a `SAFE_TO_JSON` result. `gql()` turns GQL text into a SQLAlchemy `text()` statement with `@name` parameters: a GoogleSQL lexer finds the parameters and escapes every other colon, so `(:Person)-[:Owns]->(a)` is no longer read as bind parameters, and a typed `bindparam()` reaches Spanner with its type. `graph_table()` builds `GRAPH_TABLE(graph MATCH ... RETURN ...) AS name` for a `FROM` clause. See Graph queries in the tutorial and ADR-0006.
- `OPTIONS` on the default label and on properties of a property graph, for Cloud Spanner, which accepts `OPTIONS (description, synonyms)` after `DEFAULT LABEL` and `OPTIONS (description)` after a property (not after `LABEL name`). `DefaultLabel(description=, synonyms=)` and `Described()` in `Properties()` render them with GoogleSQL string literals. Reflection reads the `options` of the metadata into `ReflectedLabel` and `ReflectedProperty` (a string or an array of strings is decoded, any other value stays as reported); `PropertyGraph.from_reflected()` rebuilds them on a default label and on properties; the signature that autogenerate compares includes them, and the graph a migration records keeps them. The emulator rejects `OPTIONS`, so a graph that uses them cannot be created there.
- A graph queries tutorial section and a tested script, `docs_src/tutorial/graph_queries_driver.py`, that run GQL through `Database.execute()` and the DB-API cursor, which send their text as written and need no `gql()`.
- Checks on Cloud Spanner of what the emulator cannot show about Spanner Graph, in `tests/cloud/test_cloud_graph_features.py`: graph algorithms run with `EXPORT DATA` through `Database.execute()` or a `read_only` or `AUTOCOMMIT` connection, and not in a read-write transaction; `RETURN n` inside `GRAPH_TABLE`; views as elements; named schemas, which Cloud accepts and the library does not support yet; and fine-grained access control, where a role sees property graphs through reflection only with `spanner_info_reader`. The limits page, the graph decision record and the role section of the Cloud guide list each result.
- A check on Cloud Spanner of the replay of the commit after DDL, in `tests/cloud/test_cloud_replay.py`: it provokes the abort of the commit through wound-wait (an older transaction writes a column the younger one read) and confirms that the replay commits when every statement affects the same number of rows and raises the original abort when one differs. The ADR of the Alembic integration describes it.
- Reflection reads the graph options of a property graph (`validate_element_key_uniqueness`, `allow_view_with_volatile_column`, `preserve_dynamic_case`) into `options` of `ReflectedPropertyGraph` when the database reports them, as Cloud Spanner does. `PropertyGraph.from_reflected()` sets the two options a graph can declare when they differ from Spanner's default, and the signature that autogenerate compares includes them with the defaults filled in, so a graph that sets `validate_element_key_uniqueness=False` is replaced when the database has it on. A database that reports none, as the emulator does, compares as equal.

### Changed

- Spanner Graph, after a review of the first implementation: the Alembic guards read the property graphs once per migration, and again only after a statement that creates or drops a graph, instead of sending a schema update for every guarded operation; `create_all()` sends no DDL for a graph that exists; `PropertyGraph` raises `ArgumentError` for a node table (or edge table) with a dynamic label that is not the only one of its kind, as Spanner requires, and compares graph, table and element names without regard to case; when a dropped or replaced graph cannot be rebuilt, autogenerate still writes the upgrade and the downgrade is a `raise NotImplementedError(...)` with the reason; a reflected element keeps its `name`, which `from_reflected()` uses as the alias when it differs from the table; the expression normalizer of autogenerate reads string literals of every form, comments and quoted identifiers with the GoogleSQL lexer; `graph_table()` raises `ArgumentError` for a body that is a `TextualSelect` (`gql(...).columns()`), `quote_identifier("")` raises `ValueError`, and `Properties()` accepts a property named `self`.
- `GraphNodeJSON` and `GraphEdgeJSON` declare `element_definition_name`, which Cloud Spanner adds to the `SAFE_TO_JSON` of an element. The documentation of Spanner Graph tells apart what holds on Cloud Spanner and what holds only on the emulator: the alias as element `name`, the options in the metadata, the grammar of `OPTIONS`, `ORDER BY` inside GQL and a `WHERE` on a `GRAPH_TABLE` column.

### Fixed

- A migration records the options of a property graph: autogenerate no longer fails with `AttributeError` for a default label with a description or synonyms, and no longer drops the description of a property when it writes the migration. A table name written in another case than the table (`NodeTable("person")` over `Person`) is the same table in `drop_all()`, `create_all()`, `to_metadata()`, the drop guard and autogenerate, and `from_reflected()` matches an edge's node reference in another case. `drop_all()` skips the graphs on a PostgreSQL-dialect database instead of raising. Many Alembic contexts on one connection share one listener. A property name that Python would read as another one is rendered through `**{...}` in a migration.
- The first Alembic migration on a new database no longer fails when Cloud Spanner aborts its commit. The insert into the version table asked for the generated `row_id` with `THEN RETURN`, so the DB-API could not run it again; it is plain DML now, and Alembic never read the key back.
- An Alembic migration that ends with DML after a schema change no longer fails when Cloud Spanner aborts the commit of that transaction (`Transaction was aborted`), which it does now and then on a real instance. The DB-API keeps the DML of the first transaction after DDL and runs it again once, in a new transaction, when its commit aborts. It does so only for DML without `THEN RETURN`, and commits only if each statement affects the same number of rows as it reported the first time; if one differs, the original abort reaches the caller, who runs the unit of work again. A transaction that read rows, and every other abort, still needs `run_transaction`. The new `replay_commit` connection option (default `True`) turns the replay off; `run_transaction` does, because it counts the attempts.
- The `bindparam()` types of a `text()` statement reach Spanner. SQLAlchemy does not call `setinputsizes` for plain text, so `bindparam("doc", type_=JSON)` was sent as `STRING` and `bindparam("v", type_=Vector(n))` as `ARRAY<FLOAT64>`, and `JSON_TYPE`, `COSINE_DISTANCE` and an `INSERT` into a `FLOAT32` column rejected them. The execution context now declares the typed binds, on both dialects and both backends. A bind with no type, and everything sent through `exec_driver_sql()`, is still inferred from the value.
- A lone `table.drop()` of a table that a registered graph uses raises `InvalidRequestError` on Cloud Spanner, as it does on the emulator. The lookup of the graph read `INFORMATION_SCHEMA` inside the read-write transaction of the drop, which Cloud Spanner rejects with "Unsupported concurrency mode", so the call failed with a `ProgrammingError`; it now runs as a single-use read.
- Autogenerate no longer fails with `KeyError` for a property graph whose edge names a node in another case than the node declares and leaves out the node columns, as in `NodeReference("person", ["id"])` over the node `Person`. `PropertyGraph` already treats the two names as one; the signature of a declared graph now resolves the reference the same way and uses the name the node declares.
- The Alembic guards of `op.drop_table`, `op.drop_column` and `op.alter_column` see a property graph created or dropped with `op.get_bind()`. They cache the graphs they read and cleared the cache only for statements that went through the operations; the connection of the migration now reports every statement that names a property graph, so DDL sent through the connection no longer leaves the cache stale and lets a guarded statement through.
- Reflection decodes the option strings of a property graph as Cloud Spanner reports them: between single quotes, with a quote doubled and no other escape, so `'it''s'` is `it's` and a backslash or a newline in a description comes back as written. The decoder read backslash escapes before, and a description with a backslash came back without it.

## [0.2.7] - 2026-12-10

No change to the library: the package has the same code as 0.2.6.

### Changed

- The headings of the advanced guide, the how-to recipes and the reference pages have explicit anchors, as the tutorial has, so a reworded heading keeps the links to it.

## [0.2.6] - 2026-12-10

No change to the library: the package has the same code as 0.2.5.

### Added

- The tutorial and guides have explicit heading anchors, a `check` box where the dialect does work for you and tooltips for two terms. `CONTRIBUTING.md` describes the documentation style.

### Changed

- The documentation header and tabs use the color of the page instead of a petrol fill, as the FastAPI documentation does, and the header shows the GitHub icon with the latest version, the stars and the forks of the repository.
- The isotype has a thin ring around it, in `isotype.svg`, `isotype-dark.svg` and `isotype-white.svg`; the favicon does not change. The header shows it in petrol at 29 px.
- The documentation site shows Release notes as a tab of its own, next to Reference, instead of a page inside About.

## [0.2.5] - 2026-12-10

No change to the library: the package has the same code as 0.2.4.

### Changed

- The Alembic example checks `DATABASE_URL` with a pydantic `Settings` in its own `config.py`, which `env.py` imports: a value that is not a Spanner URL stops the command with an error that names the variable. An empty value counts as unset, as before. The example now needs pydantic next to Alembic; the `alembic` extra is the same.
- The FastAPI example reads its settings with a pydantic model (`Settings`, in its own `config.py`, one `validation_alias` per environment variable) instead of three hand-written parsers, and takes the database from `DATABASE_URL`, the variable of the Alembic example and of the documentation scripts, instead of `DATABASE_PATH` and `AIOSPANNER_BACKEND`: the path and `?backend=` come from the URL. It needs no new dependency, since FastAPI already installs pydantic, and a wrong value raises `ValidationError`, a `ValueError` that names the variable. The tutorial describes it. No change to `aiospanner.fastapi`.

## [0.2.4] - 2026-12-10

No change to the library: the package has the same code as 0.2.3.

### Changed

- `CODE_OF_CONDUCT.md` names the email address to report a violation to, and no longer sends reports to the GitHub profile.
- Documentation fixes found by an audit against the code:
  - The DB-API page says that `partitioned_non_atomic` runs a DML statement as partitioned DML only when it has no `THEN RETURN`.
  - The migration recipe for `google-cloud-spanner` says how a transaction tag is passed to `run_in_transaction`.
  - The schema changes recipe says what `create_all` does for a table that already exists, and that a column or index added later needs its own DDL.
  - The configuration reference says that `Database.from_path` takes only the name of a backend and that `client_options` goes to `AsyncClient` on the native backend.
  - The foreign key reference says that any `ON UPDATE` other than `NO ACTION` raises `CompileError` on both dialects.
  - The troubleshooting table lists only the `SPANNER_EMULATOR_HOST` error that a connection raises.
- The tests run the pytest suite of the testing tutorial (`docs_src/tutorial/testing`), which the documentation scripts test left out.

## [0.2.3] - 2026-12-10

No change to the library: the package has the same code as 0.2.2.

### Changed

- The documentation site is published after a release, together with the upload to PyPI and the GitHub Release, and no longer on every push to `main`. It documents the latest release.
- The cloud test of ORM bulk inserts with identity keys on PostgreSQL-dialect databases runs in `run_transaction`, so a transaction Spanner aborts is retried. The cloud tests say that running the whole directory in one session needs an instance of at least 200 processing units.

## [0.2.2] - 2026-12-10

### Added

- The PEP 249 constructors in `aiospanner.dbapi`: `Date`, `Time`, `Timestamp`, `Binary`, `DateFromTicks`, `TimeFromTicks` and `TimestampFromTicks`. The `...FromTicks` functions read the seconds as UTC. Spanner has no `TIME` type, so `Time` values cannot be bound.

### Changed

- The documentation site is built with Zensical instead of Material for MkDocs, which reaches end of life on May 5, 2027. The look, the pages, the search and the `llms.txt` files stay as they were.
- The emulator tests of PostgreSQL-dialect databases cover the whole data API (`update`, `insert_or_update`, `replace`, `delete`, `delete_all`, `apply`, `batch_write`, batched writes, `column_types`, streaming and snapshots, transactions, constraint and size errors, tags and timeouts) and the DB-API (commit and rollback, buffered DDL, read-only and autocommit modes, `executemany`), on both backends. They found no bug in the library.

## [0.2.1] - 2026-12-10

### Fixed

- A plain string `server_default` on an integer, float, numeric or boolean column (`server_default="0"`) is read as a value of the column's type instead of a string literal, which Spanner rejected with "Expected type INT64; found STRING". It applies to GoogleSQL and PostgreSQL-dialect databases, to `create_table`, `add_column` and `alter_column`, and autogenerate compares it without reporting a difference. A string that is not a value of the type raises `CompileError`; other column types keep the string literal, and `sa.text(...)` still writes an expression. `alter_column` needs `existing_type` or `type_` to know the type. On PostgreSQL, `alter_column` sets the default after the type change, which Spanner would otherwise drop.

### Changed

- `uv.lock` is resolved for Python 3.11.5 and later (`environments` in `[tool.uv]`), so the development environment gets the releases of `soupsieve`, a dependency of the docs build, that fix its published advisories. The library still supports Python 3.11.0 and later.

## [0.2.0] - 2026-12-09

### Added

- `aiospanner.fastapi`, behind the `fastapi` extra: `spanner_lifespan` and `spanner_resources` open a `Database` and an `AsyncEngine` over one Spanner client and close them in order; `Session`, `Reader`, `Spanner` and `Resources` are dependencies for routes; `register_error_handlers` maps `IntegrityError` to 409, `DataError` to 422, `OperationalError` and a pool timeout to 503 with `Retry-After`, a mutation of a missing row to 404 and the other database errors to 500, or 400 for a `ProgrammingError` with `programming_error_status=400`, without Spanner's message. `map_database_error` is the same mapping as a function, and `spanner_dependencies` serves apps with several databases. It works with both backends and both dialects. See the FastAPI integration page of the documentation and ADR-0005. The `fastapi` keyword and the `Framework :: FastAPI` classifier are back.
- Alembic migrations on GoogleSQL and PostgreSQL-dialect databases, with the native and the threaded backend: `pip install "aiospanner[alembic]"`, Alembic's async `env.py` template and `alembic upgrade`, `downgrade`, `revision --autogenerate` and `--sql`. The dialect registers `aiospanner.alembic.SpannerImpl` when Alembic is installed. The implementation keeps the version in a table with a generated key, because Spanner cannot update a primary key column, renders `alter_column` in Spanner's syntax, raises `CommandError` before sending DDL for what Spanner cannot do (renaming a column, changing a primary key, comments) and drops a table's indexes before the table. Autogenerate reports no false differences on either dialect and compares the options that change an index, and proposes missing vector indexes. See the Migrations with Alembic page and ADR-0004.
- Alembic sets the default of a column again after a change of type, because Spanner drops it, and `op.drop_table(if_exists=True)` of a table that does not exist is a no-op. The vector index compiler accepts an untyped first column, which is how `op.create_index` names it. `aiospanner.alembic` is imported when the URL is resolved and Alembic is installed; an Alembic too old to import it gives a warning instead of an error. The `alembic` keyword is back in the package metadata.
- `examples/alembic`, a project with an async `env.py`, a data migration that uses an autocommit block and a script that runs it on both backends and dialects, and cloud tests that run it and `examples/fastapi` on a real database.
- `examples/fastapi` uses `aiospanner.fastapi` for its lifespan, session dependencies and error handlers, and adds its own settings, tables and routes: it pages `GET /items` with a keyset instead of `OFFSET`, loads rows in bulk with `Database.insert_or_update` over the client of the engine, reads its settings from environment variables and has tests for every route and status code. The web app chapter of the tutorial covers them. A mutation of a missing row is a 404 and a `ProgrammingError` a 400 there; the package answers 500 for a `ProgrammingError` unless `programming_error_status=400` is given. The logger of the unexpected database errors is `aiospanner.fastapi`.

### Changed

- The documentation site shows the version of the library in its header and in the title of each page. A MkDocs hook reads it from `pyproject.toml` when the site is built, and the site is built from `main`, so it is the latest release.

### Fixed

- Three tests of the FastAPI example that need the emulator are marked `integration`, so `pytest tests/unit tests/docs` passes without it.

## [0.1.0] - 2026-12-09

### Added

- `ReadOptions(timeout=...)` and `TransactionOptions(timeout=...)` set, in seconds, the deadline of each request a query or statement sends, and `Database.update_ddl(timeout=...)` how long to wait for a schema change before raising `OperationalError`. The DB-API passes on the timeout of its `staleness` options. On the threaded backend a timeout also frees the worker thread.
- `column_types` on `Database.insert`, `update`, `insert_or_update`, `replace`, `write` and the `Mutation` class methods converts mutation values to their column type, as declared query parameters are: an `int` for a `FLOAT64` column is sent as a float and a `float` for a `NUMERIC` column as a `Decimal`. Spanner rejects both without it.
- Support for Cloud Spanner databases created with the PostgreSQL interface, in the SQLAlchemy dialect, the DB-API and the data API. `DatabaseConfig(dialect="postgresql")`, `Database.from_path(..., dialect="postgresql")`, `dbapi.connect(..., dialect="postgresql")` and the URL option `?dialect=postgresql` select it; `googlesql` stays the default. See the PostgreSQL-dialect databases page of the advanced guide and ADR-0003.
- `SpannerPGDialect`, served for `?dialect=postgresql` URLs under the same `spanner+aiospanner` name. It compiles `$n` parameters, double-quoted identifiers, `RETURNING`, PostgreSQL types, `INTERLEAVE IN PARENT`, `TTL`, `INCLUDE`, `ON CONFLICT` upserts, table and statement hints, the `spanner.*` vector distance functions and `USING scann` vector indexes, and reflects the schema from `information_schema`.
- The DB-API and the data API take `$1`, `$2` parameters on PostgreSQL databases: a cursor accepts a sequence or a mapping keyed `p1`, `p2`, and `Decimal` and mapping values are sent as `PG_NUMERIC` and `PG_JSONB`. `classify()` and `split_statements()` take a `dialect` and read PostgreSQL strings, `$$` quoting and nested comments.
- The first connection of a SQLAlchemy engine checks that the database speaks the dialect of the URL and raises `ArgumentError` if it does not. A role that cannot read `information_schema.database_options` skips the check.
- `aiospanner.testing.create_database(..., dialect="postgresql")`, a `dialect` argument for the `spanner_database_factory` fixture and a `spanner_pg_database_path` fixture, which drops its database when the test ends.
- `quote_force_index` and `postgresql_param_type` in the public API of `aiospanner.sqlalchemy.compiler` and `aiospanner.params`.
- `spanner_database_factory` yields a `DatabaseFactory`. It is still called as `await factory(ddl)`, and `await factory.drop(path)` drops a database at once, for fixtures that create a database for every test. Databases not dropped that way are still dropped at the end of the session.
- `SECURITY.md`: supported versions, how to report a vulnerability privately, the scope of reports and how to use aiospanner safely (raw SQL APIs, access control, credentials, the emulator).

### Changed

- Development builds are published to TestPyPI on every push to the `develop` branch, as `X.Y.Z.dev<timestamp>`. Releases are tags on `main` and go to PyPI.
- The `Publish` workflow runs the jobs of `ci.yml` first and publishes to TestPyPI or PyPI only when they pass. CI fails when `uv.lock` does not match `pyproject.toml`, runs on Ubuntu 24.04 and the emulator image pinned by digest, and the sdist includes the files its tests read.
- The documentation site is published from `main` only, so it documents the latest release and a push to `develop` does not change it. Its edit links open the files on `develop`, where pull requests go. `version` in `pyproject.toml` holds the next release, `0.1.0`.
- The package description and keywords mention PostgreSQL-dialect databases, vector search and SQLAlchemy 2.1, and the `Framework :: Pytest` classifier is set.
- `force_index()` stores the index name unquoted and each dialect quotes it when it compiles the statement. The SQL it produces for GoogleSQL does not change.
- The first connection of an engine runs one extra `SELECT` on `information_schema.database_options`.
- `backoff_delay` of `aiospanner.errors`, and `INT64_MAX`, `VECTOR_INDEX_OPTIONS` and `json_path` of `aiospanner.sqlalchemy.compiler`, are now private (`_backoff_delay`...): they were never documented. `TransactionFn` is in `aiospanner.backends.base.__all__`.
- DDL on a read-only DB-API or SQLAlchemy connection (`read_only=True`) raises `ProgrammingError`, as DML already did. Before, the DDL ran, in autocommit mode at once and otherwise at commit.
- `repr()` of a `DatabaseConfig` leaves out `credentials` and `client_options`, so a logged configuration or a traceback does not show credentials or an API key.
- `docker/compose.yml` publishes the emulator ports on `127.0.0.1` only. The emulator has no authentication, and before it listened on every network interface of the host.
- The `/search` endpoint of `examples/fastapi` accepts `k` from 1 to 100.
- The README, the home page and the package description say that aiospanner is an unofficial project, not affiliated with Google.
- The guide to migrate from `sqlalchemy-spanner` explains how both packages coexist in one environment: their URL schemes, the shared check of `spanner_*` arguments and why the bare `spanner://` URL selects aiospanner.
- The documentation site is reorganized: a home page with a feature overview and a comparison with other Spanner libraries, a features page, an async concepts page, a ten-chapter tutorial, an advanced user guide, how-to recipes (other async frameworks and workers, vector recall, migrating from `sqlalchemy-spanner`), a reference page per module (now including the async DB-API, the backends, the Spanner types and the pytest plugin) and an alternatives page.
- Every example in the documentation is a file under `docs_src/`, included in the pages and run by `tests/docs` against the emulator on both backends. The FastAPI example in `examples/fastapi` is covered by the same tests.
- The site publishes `llms.txt` and `llms-full.txt`, and a page for coding agents lists the rules that prevent most bugs.
- The site includes `SECURITY.md`.
- `SECURITY.md` also lists `execute_sql()`, `execute_update()` and `batch_update()` of data API transactions among the APIs that take SQL as written.
- The project has a visual identity: an isotype, a favicon and a petrol color palette with light and dark tokens, under `docs/assets/brand/` and `docs/stylesheets/brand.css`.
- The documentation site uses the isotype, the favicon, the petrol palette in both themes and the IBM Plex Sans and JetBrains Mono fonts. A Brand page under About lists the files, the colors with their measured contrast and the usage rules.
- The README shows the isotype above the title, in a light and a dark version.
- The documentation build checks the anchors of internal links, so a moved or renamed section fails the build.
- The web app tutorial says that the `fastapi` extra installs only FastAPI, the FastAPI example no longer says there is no integration "yet", the home page no longer gives a wrong line count for the quickstart, and the page for coding agents points contributors to `AGENTS.md`. The recipe for other async frameworks has one title in the navigation and in every link.
- The guides use one term per Spanner concept: a single read for a one-statement read-only transaction, a snapshot for a multi-statement one, and a key range for what Spanner calls a split of a table.
- A Type mapping page in the reference lists the Spanner column type of every Python and SQLAlchemy type on GoogleSQL and PostgreSQL-dialect databases, the exact Spanner types, how values are read back and converted, and the types Spanner does not have. The tutorial, the data API, SQLModel and PostgreSQL pages link to it instead of repeating the tables. An `Interval` column no longer appears to fail with `CompileError`: it is stored as a timestamp.
- A Schema options page in the reference lists the 15 `spanner_*` arguments of tables, columns, foreign keys, indexes and vector indexes, what each renders on GoogleSQL and PostgreSQL-dialect databases, and what reflection returns. The reference for the SQLAlchemy dialect documents `get_vector_indexes()`.
- A Configuration and execution options page in the reference lists the settings of a connection for the URL, `connect_args`, `Database.from_path` and `dbapi.connect`, the pool options and every execution option. The engine options and data API pages link to it instead of repeating the tables.
- A Versions and compatibility page in the reference states the supported Python, SQLAlchemy, `google-cloud-spanner` and emulator versions and includes the status table of the README. A test fails when the page and `pyproject.toml` or `docker/compose.yml` disagree. A Glossary page defines the terms the documentation uses.
- A Spanner for SQLAlchemy users page under Learn explains the transaction kinds, aborts, sessions, DML and mutations, commit limits, schema changes, keys and the emulator, and links each topic to the page that covers it. The emulator table of the limitations page lists five more differences.
- Each repeated explanation now lives on one page and the others link to it: partitioned DML rules, the backend comparison, impersonated credentials, the list of APIs that take SQL as written, and why `read_only=True` is not access control.
- The DB-API page includes its retry example from a tested script in `docs_src/` and no longer repeats the connection and cursor tables of the reference.
- Two how-to recipes: apply schema changes (add a column and an index to a table that holds data, with a tested script) and migrate from the google-cloud-spanner client (a table of equivalent calls and the ones with no counterpart).
- A Troubleshoot an error page lists the messages you can see, grouped by task, and links each to the page that explains it.
- The Learn page is now Choose your path: six reading lists by kind of project and a table to choose between the ORM, Core, the data API and the DB-API. The home page puts the install and the first example before the feature list and ends with one card per path, and the README, features page, advanced guide and testing chapter link to the paths.
- Each advanced guide and how-to recipe ends with a Related section of up to four links: the tutorial chapter, sibling guides and the reference page for its topic.
- The tests and `docker/compose.yml` use Spanner emulator 1.5.60. On PostgreSQL-dialect databases it accepts `USING scann` vector indexes and the `spanner.approx_*` functions, which 1.5.59 rejected, so the integration tests now create a vector index, reflect it and run approximate searches. The emulator does not enforce the rules of an approximate search on those databases: the PostgreSQL-dialect databases and limitations pages say what it accepts.
- aiospanner is published on PyPI. The README, the documentation and the FastAPI example install it with `pip install aiospanner` instead of a pre-release build from TestPyPI, and `SECURITY.md` supports the latest release. Development builds of `develop` still go to TestPyPI.

### Removed

- The `alembic` extra, which installed Alembic but no code used it, and `pydantic-settings` from the `fastapi` extra. The `fastapi` extra installs FastAPI only, to run `examples/fastapi`. They come back with the integrations that need them.

### Fixed

- Reflection on GoogleSQL databases ignores the case of the names you ask for, as GoogleSQL does: `Table("singers", autoload_with=...)` reflects a table created as `Singers` instead of raising `NoSuchTableError`, and `has_table()`, `has_index()`, `has_sequence()`, `get_view_definition()` and `get_vector_indexes()` agree. A request that spells one name several ways gets an answer under each spelling.
- A reflected `NOT ENFORCED` foreign key keeps `spanner_not_enforced=True` on the `ForeignKeyConstraint`. The flag was returned where SQLAlchemy does not read it, so `create_all()` on reflected metadata made the key enforced.
- A table hint written with `with_hint()` that holds several hints, such as `FORCE_INDEX=ix,GROUPBY_SCAN_OPTIMIZATION=TRUE`, quotes only the index name; the whole text after `FORCE_INDEX=` was quoted as one name. The `FORCE_INDEX` key matches in any case, a name already in quotes is kept, and an empty name raises `ArgumentError`.
- `force_index()` accepts only Spanner names: a letter followed by up to 127 letters, digits or underscores, or `_BASE_TABLE`. On PostgreSQL databases a quoted name inside the `/*@ ... */` hint comment could otherwise end the comment early.
- Splitting a DDL script on semicolons reads a backslash-escaped backtick inside a quoted name (`` `a\`;b` ``) as part of the name, as GoogleSQL does, instead of ending the name there.
- A `JsonObject` that holds an array, written as a mutation value or a parameter without a declared type, is sent as that array. It was copied into a dict first, so `JsonObject([1, 2])` was stored as `{"0": 1, "1": 2}`.
- A commit with insert mutations begins its transaction before committing, so a commit the client resends after a lost answer is not applied twice and does not fail with `IntegrityError` after storing its rows. Other mutations still commit as blind writes; the data API page lists what a replay of those can do. The threaded backend encodes the mutations in its thread pool.
- A mutation row that does not have one value per column raises `ValueError` when the `Mutation` is built.
- `BYTES` and `JSON` fields of a `STRUCT` in query results, such as `ARRAY(SELECT AS STRUCT ...)`, are converted like top-level columns: `bytes` instead of base64 text, and plain Python objects for JSON.
- A `REAL` column on a PostgreSQL-dialect database binds its parameters as `FLOAT32`. They were `FLOAT64`, so `r = 0.1` widened the column and matched no row.
- A rollback on the threaded backend runs after a statement of the same transaction that is still running in a worker thread, for example after its task was cancelled or timed out. It could run first, find no transaction yet, and leave the one the statement then began holding its locks until Spanner expired it. The rollback runs in the thread pool without making the caller wait, so a timeout still returns on time; a commit waits for the statement.
- Closing the threaded backend fails the calls still waiting for a worker, and those whose channel it closes, with `InterfaceError`. They raised `CancelledError` in tasks that were never cancelled, or a bare `ValueError`.
- A session that cannot go back to its pool after a commit or rollback is logged on the `aiospanner` logger instead of replacing the outcome: a successful commit no longer raises because the backend closed meanwhile. An `aiospanner` error is a warning; anything else is an error with its traceback.
- Closing a backend also closes the channel of the database admin client that schema changes open.
- `BatchLimits(max_bytes=...)` counts the bytes the data API really sends. A value was sized by its Python type, so a 768-dimension `FLOAT64` embedding counted 6,146 bytes and takes 8,454, and an integer counted 8 bytes while it travels as decimal text. Large writes split into a few more commits, so the row data of a commit no longer goes over the 100 MiB limit because it was underestimated. Sizing an embedding is about as fast as before.
- The first read-write statement after a DB-API or SQLAlchemy connection applied DDL is retried once when Cloud Spanner aborts its transaction, which it can do right after a schema change (`Database schema probably changed during transaction, retry may succeed`). Only a statement that opened its transaction is retried, so nothing read or written is lost. Other connections, and an abort at commit, still need `run_transaction`.
- Integer `//` rounds down as in Python: `-7 // 2` is `-4`. `DIV` truncates toward zero, so the dialect renders `DIV(a, b)` minus one when the division is inexact and the operands have different signs.
- A `Decimal` that `NUMERIC` cannot hold (more than 9 significant decimals, `NaN` or infinite) raises `DataError`. It reached the caller as a bare `ValueError` or `TypeError` from the client.
- `with_for_update(nowait=..., skip_locked=..., of=..., read=..., key_share=...)` raises `CompileError`. The options were dropped and a plain `FOR UPDATE` sent, so a query that meant to skip locked rows waited for them.
- The error of a `BatchWrite` stream that breaks halfway carries `partial_batch_results`, the responses received before the failure. They were lost, so the caller could not tell which groups were committed.
- `Index(..., unique=True)` and `Column(unique=True, index=True)` are documented as plain `UNIQUE` indexes, where `NULL` counts as a value, against `UniqueConstraint`, which allows several `NULL` rows. `spanner_null_filtered=True` on the `Index` gives the second behavior.
- `metadata.drop_all()` and `Table.drop()` drop the secondary indexes and unique constraints of a table before its `DROP TABLE`, which Spanner rejects while the table has indexes. The statements run in the same schema batch, with `IF EXISTS`.
- A schema update that fails on Cloud Spanner is translated by its status code, as it already was on the emulator: a `Duplicate name in schema` error is a `ProgrammingError`, an `ALREADY_EXISTS` one an `IntegrityError`. The operation reports its status without a code of its own, so these errors were a plain `DatabaseError`.
- A `NOT NULL` violation that Cloud Spanner reports as `... must not be NULL in table ...` raises `IntegrityError`.
- `select().offset(n)` without a `limit()` renders `LIMIT 4611686018427387904 OFFSET n`: Cloud Spanner adds the two values, so the previous maximum `INT64` limit overflowed.
- `DropConstraint` of a `UniqueConstraint` drops the index that its `CREATE` made: an unnamed constraint is `uq_<table>_<columns>` in both, where the `DROP` used to fail with a bare `AssertionError`. `DropConstraint(..., if_exists=True)` renders `DROP INDEX IF EXISTS`.
- `THEN RETURN` (and `RETURNING` on PostgreSQL) inside a string literal, a quoted identifier or a comment no longer makes the DB-API classify a text `INSERT`, `UPDATE` or `DELETE` as returning rows. Before, such a statement skipped partitioned DML in `partitioned_non_atomic` autocommit mode.
- `bytearray` and `memoryview` parameters are sent typed as `BYTES`. Untyped, they reached Spanner as base64 text.
- `BatchLimits(max_bytes=...)` raises `ValueError` above the 100 MiB limit of a commit, as `max_mutations` already did.
- A `CREATE` of an object whose name is taken (`Duplicate name in schema`) raises `ProgrammingError`, not `IntegrityError`.
- Rolling back a native-backend transaction swallows a `RetryError` or a `google-auth` error, as the threaded backend already did.
- `run_transaction(max_attempts=0)` raises `ValueError` instead of running once.
- `force_index()` on an alias, such as `aliased(Singer)` or `table.alias("s")`, puts the hint between the table name and the alias: `singers@{FORCE_INDEX=idx} AS s`. Before, it rendered `singers AS s@{FORCE_INDEX=idx}`, which Spanner rejects with a syntax error.
- The `spanner_database_path` fixture of the pytest plugin drops its database when the test ends. Before, every database waited for the end of the session, so a suite with more than about 100 database tests failed with `429 Too many databases for instance`: the emulator allows 100 databases per instance.
- The documentation said that the emulator rejects statement hints on PostgreSQL-dialect databases. It implements only some hints, on both dialects: it accepts `USE_ADDITIONAL_PARALLELISM`, `SCAN_METHOD` and `LOCK_SCANNED_RANGES` and fails others, such as `OPTIMIZER_VERSION`, with `Unsupported hint`. The hints, PostgreSQL-dialect databases, limitations and troubleshooting pages now say so.

## [0.1.0.dev3] - 2026-12-08

### Added

- `examples/fastapi`: a FastAPI app on the SQLAlchemy dialect with a script that runs it against the Spanner emulator on both backends.

## [0.1.0.dev2] - 2026-12-08

### Added

- The package is licensed under the Apache License 2.0: a `LICENSE` file at the repository root, shipped in the wheel and the sdist, and the `license` and `license-files` metadata (`License-Expression: Apache-2.0`).
- Project URLs in the package metadata: homepage, repository, issues, changelog and documentation.
- Vector search helpers in `aiospanner.sqlalchemy`. `cosine_distance`, `euclidean_distance` and `dot_product` render `COSINE_DISTANCE`, `EUCLIDEAN_DISTANCE` and `DOT_PRODUCT` for K-nearest neighbors queries. `approx_cosine_distance`, `approx_euclidean_distance` and `approx_dot_product` render the `APPROX_*` functions for approximate nearest neighbors queries, with `options => JSON '{"num_leaves_to_search": N}'` or `JSON '{"pct_leaves_to_search": P}'`. Spanner requires one search option, so they take exactly one of the keyword arguments `num_leaves_to_search` (a positive `int`) and `pct_leaves_to_search` (above 0.0 and at most 100.0, always rendered with a decimal point), and one argument must reference a column. One argument must be an expression of `Vector` or float `ARRAY` type; a list, tuple or numpy array on the other side is bound with that type, so it is sent as `ARRAY<FLOAT32>` or `ARRAY<FLOAT64>` like the column, with every element converted to `float`. Invalid arguments raise `InvalidVectorQueryError` when the function is built: no vector expression, a value that is not a vector of finite numbers (an empty vector, a numpy scalar, `None`, NaN or infinite elements), a length that differs from the column's dimensions, a zero vector for a cosine distance, or two `Vector` arguments of different dimensions or element type. The functions compile for the Spanner dialect only.
- Vector index DDL: `Index(..., spanner_vector=True, spanner_distance_type="COSINE")` renders `CREATE VECTOR INDEX`, so `metadata.create_all()` and `Index.create()` create it. `spanner_tree_depth`, `spanner_num_leaves`, `spanner_num_branches`, `spanner_disable_search` and `spanner_storing` set the options and stored columns; `spanner_num_branches` needs `spanner_tree_depth=3` and must be fewer than `spanner_num_leaves`. The embedding column comes first and further plain columns become extra key columns (`ON docs (embedding, category)`). A nullable embedding gets the `WHERE embedding IS NOT NULL` that Spanner requires, and `spanner_null_filtered_columns` adds `AND column IS NOT NULL` for key or `STORING` columns. An invalid option, an embedding that is not a `Vector`, an array, vector or `JSON` extra key column, or a `UNIQUE`, `NULL_FILTERED` or interleaved vector index raises `CompileError`. Vector indexes stay out of `get_indexes()`; `get_vector_indexes()` reflects them.

### Changed

- The package metadata no longer lists the `fastapi` and `alembic` keywords or the `Framework :: FastAPI` classifier. They come back with the integrations that implement them.

### Fixed

- A `google.api_core.exceptions.RetryError`, raised when the client gives up retrying a transient failure, raises `OperationalError` instead of `InterfaceError`, which means misuse of the interface.
- The `request_tag` execution option applies to every statement SQLAlchemy sends for a multi-row `INSERT`. Before, only the first batch of insertmanyvalues carried the tag.
- Cancelling the consumer of `Database.stream()` on the threaded backend no longer closes the snapshot while a worker thread is still reading from it: closing waits for that read. The documentation of `Database.stream()` now says to close an iterator you stop early with `contextlib.aclosing()`.
- An `INSERT` of several rows through SQLAlchemy's insertmanyvalues sends every value with the type of its column. This is the path of `session.add_all()` for models with a key generated in Python (the ORM asks for the inserted rows back) and of `insert().returning(...)` with a list of rows. Before, every value of those statements was sent with a type inferred from the Python value, so the insert failed for `Vector`, `FLOAT32` and `ARRAY(FLOAT32)` columns (`Value has type ARRAY<FLOAT64> which cannot be inserted into column embedding, which has type ARRAY<FLOAT32>`) and for `JSON` columns (`Value has type STRING which cannot be inserted into column ..., which has type JSON`), on both backends. Single-row inserts, `executemany` without `RETURNING` and `insert().values([...])` were not affected. The dialect works around a parameter naming mismatch in SQLAlchemy 2.1; a unit test fails if a SQLAlchemy release changes the naming.
- An `int` bound to a `FLOAT64` or `FLOAT32` parameter is sent as a float, and a `float` bound to a `NUMERIC` parameter as a `Decimal` rounded half away from zero to 9 decimal places from the float's shortest decimal representation, which can differ from `CAST(x AS NUMERIC)` in the last digit, whatever the caller's `decimal` context; arrays of those types convert their elements the same way. Pass a `Decimal` to get exact values, or an error instead of rounding. Before, Spanner rejected them (`Could not parse 1 as a FLOAT64`) wherever the type was declared: SQLAlchemy statements built from expressions and `param_types` of the data API. Through insertmanyvalues an `int` for a `Float` column only worked because its type was inferred as `INT64`; it keeps working now that the column type is sent.
- Names in SQL can no longer end their quotes or break the statement:
  - Quoted identifiers (tables, columns, indexes, labels) escape backslashes, backticks and control characters with a backslash, as GoogleSQL requires. Before, a backtick ended the quotes early: an index `"ix`1"` on a table `"do`cs"` rendered ``CREATE VECTOR INDEX `ix`1` ON `do`cs` ``, which let a name inject SQL. Spanner DDL accepts only letters, digits and underscores in table, column and index names, so such tables still cannot be created; labels and other quoted names in queries now round-trip.
  - Parameter names built from column keys or `bindparam()` names hold only ASCII letters, digits and underscores: any other character becomes `_` and a leading digit gets a `_` before it. Names that end up alike are made distinct by SQLAlchemy, which appends `__<n>`. Before, a column key such as ``"a`b,c"`` or `"my-col"` was rendered as is (`@a`b,c`, `@my-col`) and Spanner rejected the statement. The keys used in Python do not change.
  - A multi-row `INSERT` in which a bound parameter outside `VALUES` (in `RETURNING`, for example) ends up with the name of a row parameter raises `CompileError` instead of returning wrong results. SQLAlchemy 2.1 names row `i` of a `VALUES` parameter `<key>__<i>`, the same form it uses to keep escaped names distinct, and overwrites the other parameter's value with the row's: `bindparam("a-b", 100)` next to a column `a_b` is sent as `@a_b__1`, which in a two-row insert is row 1 of `a_b`. Rename the parameter with letters, digits and underscores, or insert the rows one at a time.
  - Known limitation: a `bindparam(..., literal_execute=True)` whose name needs escaping fails at execution with `KeyError` inside SQLAlchemy. Name `literal_execute` parameters with letters, digits and underscores only.
  - `force_index()` quotes the index name like any identifier, so a reserved word such as `where` works and a name cannot add SQL to the hint. An empty name raises `ArgumentError`.
- `IS NULL` and `IS NOT NULL` on a `Vector` column, and ORM aliasing and statement traversal of one, no longer emit a SQLAlchemy 2.1 deprecation warning: `Vector` declares its operator classes.
- A `google.auth` exception, such as `DefaultCredentialsError` when no credentials are found, raises `OperationalError` on both backends instead of escaping raw. It applies when `open()` creates the client and when a call to Spanner raises a `google.auth` exception directly; a token refresh that fails inside a gRPC call still surfaces as the gRPC status of that call. The message keeps the original text and adds a hint for missing credentials, a failed refresh or an unreachable credentials endpoint; the original exception is kept as `__cause__`. Code that caught `google.auth` exceptions should catch `OperationalError` and inspect `__cause__`. Through SQLAlchemy it surfaces as `sqlalchemy.exc.OperationalError`.
- The native backend no longer translates exceptions raised by the caller's unit of work in `run_in_transaction` or by the block of a read-only transaction, matching the threaded backend: they propagate untouched. Errors of the statements inside, and of the client's begin, commit and snapshot calls, are still translated.

## [0.1.0.dev1] - 2026-11-18

### Added

- Retries tell Spanner which transaction they replace, so Spanner raises their lock priority. It applies to `aiospanner.sqlalchemy.run_transaction` and to `run_in_transaction` on the threaded backend; the native backend already did it through the client. See ADR-0002.
- `ReadWriteTransaction.transaction_id`, `Backend.begin(retry_of=...)`, `Database.transaction(retry_of=...)`, `TransactionAbortedError.transaction_id`, the `retry_of` attribute of a DB-API connection and the `retry_of` connection execution option, for retries written by hand.
- Documentation: a quick start in the README, guides for transactions with SQLAlchemy and for the data API, an API reference, `ARCHITECTURE.md` and `CONTRIBUTING.md`.
- An `aiospanner` error that interrupts a write split into several commits (`Database.write()`, `insert()`, `update()`, `insert_or_update()`, `replace()` and `delete()`) carries the `WriteResult` of the commits that were applied in `partial_result`. Any exception in that case gets a note with the counts.
- `connect_args` of a SQLAlchemy engine accepts the `DatabaseConfig` fields other than `path`, such as `credentials` and `client_options`. `aiospanner.dbapi.connect(config=..., **options)` replaces the fields of the configuration with the options.
- `AsyncConnection.terminate()` in the DB-API closes a connection from code that cannot await.
- `raw_connection.driver_connection` of a SQLAlchemy connection returns the `aiospanner.dbapi.AsyncConnection`.
- A `cloud` test suite (`tests/cloud/`) that runs the data API, reads, transactions, access control, vector search and SQLAlchemy against a real Cloud Spanner instance. It runs only with `--run-cloud`, takes the instance from `AIOSPANNER_CLOUD_INSTANCE` (`projects/<project>/instances/<instance>`) and authenticates with Application Default Credentials. It creates databases named `aiosp-<yymmddhhmm>-<hex>` (UTC) and drops them when the session ends; a `CloudCleanupWarning` names any it could not drop. Prerequisites: `SPANNER_EMULATOR_HOST` unset or empty (with `--run-cloud` a non-empty value fails the run), an Enterprise-edition instance for the vector index, and an Application Default Credentials principal that can create and drop databases and use the fine-grained access control role of the access control tests.

### Changed

- Query results resolve the conversion of each column once per result set instead of once per value. Rows without `BYTES`, `JSON` or array columns are returned as they come from the client: 50,000 rows of six plain columns take 2 ms instead of 460 ms.
- Arrays of plain values, such as embeddings, are bound without converting each element: a 768-dimension vector bound with its declared type takes 12 µs instead of 1.1 ms.
- Reflection asks `INFORMATION_SCHEMA` for the table and view names once per inspector and for the indexes once, instead of once per reflected aspect. A `MetaData.reflect(views=True)` of four tables runs 8 queries instead of 23. `Inspector.has_table()`, `has_index()` and `has_sequence()` are cached like the other inspector methods: after DDL, call `Inspector.clear_cache()` or use a new inspector. `create_all()` and Alembic are not affected, because they ask the dialect directly.
- A check constraint or `NOT NULL` violation raises `IntegrityError` (it was `DataError` and `ProgrammingError`), and a value longer than its column raises `DataError` (it was `ProgrammingError`).
- The SQLAlchemy URL rejects unknown query string options with `ArgumentError` instead of ignoring them.
- `aiospanner.dbapi.connect()` raises `InterfaceError` for an option that is not a `DatabaseConfig` field, and when options are combined with `backend`.
- `QUALIFY` is no longer quoted as a reserved word; `GRAPH_TABLE` is.
- `PERMISSION_DENIED` from Spanner, such as a database role without the needed grant, now raises `ProgrammingError` instead of `OperationalError`, as other PEP 249 drivers do for missing privileges. Through SQLAlchemy it surfaces as `sqlalchemy.exc.ProgrammingError`. `UNAUTHENTICATED` still raises `OperationalError`.

### Removed

- The `otel` extra, which no code used.

### Fixed

- A write split into several commits starts no further commit after one fails. The remaining commits used to keep running in the background after the error was raised, at any `concurrency`.
- An aborted batch DML statement inside `run_in_transaction` on the native backend is retried; it failed with `IndexError` in the client's retry loop. It affected `executemany` in autocommit mode and `ReadWriteTransaction.batch_update`.
- `literal_binds` renders literals by column type: enums as their stored string, `JSON` values as `JSON '...'`, and arrays and vectors with their element type (`ARRAY<FLOAT32>[...]`). Enums raised `CompileError`, and Spanner rejected the untyped vector literal.
- `TransactionOptions.priority` applies to every statement of a read-write transaction and to the commit of `run_in_transaction` on the native backend, which ignored it.
- Committing a transaction whose only statement failed raises `InterfaceError` instead of a bare `ValueError`.
- A failed DML statement no longer marks the transaction as having written, which made later DDL in the same DB-API transaction fail.
- Connections opened in a new event loop no longer reuse the backend of a closed loop.
- A connection discarded by the SQLAlchemy pool without a graceful close releases its reference to the shared backend, which closes when it was the last one.
- The threaded backend closes its gRPC channel on `close()` and shuts its thread pool down when `open()` fails.
- Opening a database now raises `ConfigurationError` when `SPANNER_EMULATOR_HOST` would override the configuration: when the variable is set, even to an empty value, and the configuration has no emulator host, or when it is non-empty and differs from the configured `emulator_host`. google-cloud-spanner reads the variable itself and ignores any other host, so `emulator_host=None` still reached the emulator, a different `emulator_host` was silently ignored, and an empty value failed with "Failed to create channel to ''". `DatabaseConfig` treats an empty variable as unset.
- Change stream queries raise `NotSupportedError`, with the original `OverflowError` as `__cause__`, instead of an `OverflowError` outside the PEP 249 hierarchy: google-cloud-spanner cannot decode their result metadata ([googleapis/google-cloud-python#19127](https://github.com/googleapis/google-cloud-python/issues/19127)).

[Unreleased]: https://github.com/dammianhr/aiospanner/compare/v0.3.2...HEAD
[0.3.2]: https://github.com/dammianhr/aiospanner/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/dammianhr/aiospanner/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/dammianhr/aiospanner/compare/v0.2.7...v0.3.0
[0.2.7]: https://github.com/dammianhr/aiospanner/compare/v0.2.6...v0.2.7
[0.2.6]: https://github.com/dammianhr/aiospanner/compare/v0.2.5...v0.2.6
[0.2.5]: https://github.com/dammianhr/aiospanner/compare/v0.2.4...v0.2.5
[0.2.4]: https://github.com/dammianhr/aiospanner/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/dammianhr/aiospanner/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/dammianhr/aiospanner/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/dammianhr/aiospanner/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/dammianhr/aiospanner/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/dammianhr/aiospanner/compare/v0.1.0.dev3...v0.1.0
[0.1.0.dev3]: https://github.com/dammianhr/aiospanner/compare/v0.1.0.dev2...v0.1.0.dev3
[0.1.0.dev2]: https://github.com/dammianhr/aiospanner/compare/v0.1.0.dev1...v0.1.0.dev2
[0.1.0.dev1]: https://github.com/dammianhr/aiospanner/releases/tag/v0.1.0.dev1
