---
description: "Rules, API choice and pitfalls for coding agents that write code with aiospanner, the async Cloud Spanner toolkit for Python."
---

# Use with coding agents

This page is for coding agents, and for developers who review their output. It packs the rules that prevent most aiospanner bugs into one page. Each rule links to the page that explains it.

To work on aiospanner itself with a coding agent, read `AGENTS.md` in the [repository](https://github.com/dammianhr/aiospanner/blob/main/AGENTS.md) instead.

## Machine-readable docs

- [`llms.txt`](https://dammianhr.github.io/aiospanner/llms.txt): an index of the documentation pages, each with a one-line description.
- [`llms-full.txt`](https://dammianhr.github.io/aiospanner/llms-full.txt): the whole documentation in one Markdown file.

Both are generated from these pages when the site is built.

## Facts to start from

- Package: `aiospanner`, Python 3.11 or later, GoogleSQL databases, and PostgreSQL-dialect ones with `?dialect=postgresql` (see `advanced/postgresql.md`). Install: `pip install aiospanner`.
- Engine URL: `spanner+aiospanner:///projects/<project>/instances/<instance>/databases/<database>`. Allowed query options: `backend` (`native` or `threaded`), `emulator_host`, `database_role`, `max_workers`, `dialect` (`googlesql` or `postgresql`). Pass credentials with `connect_args={"credentials": ...}`, never in the URL; prefer attached service accounts or Workload Identity Federation over key files.
- Emulator: `SPANNER_EMULATOR_HOST=localhost:9010` makes every client use it, with anonymous credentials. Publish its ports on `127.0.0.1` only and never load real data into it. `aiospanner.testing.create_database()` returns the path of a new empty database.
- Imports:

    ```python
    from aiospanner import Database, Mutation, BatchLimits, ReadOptions, TransactionOptions
    from aiospanner.sqlalchemy import (
        Vector, cosine_distance, euclidean_distance, dot_product,
        approx_cosine_distance, approx_euclidean_distance, approx_dot_product,
        force_index, statement_hint, run_transaction, is_aborted,
        gql, graph_table, quote_identifier, PropertyGraph, NodeTable, EdgeTable,
        NodeReference, GraphLabel, DefaultLabel, AllColumns, NoProperties, Properties, Described,
    )
    from aiospanner.testing import create_database, drop_database
    ```

- Alembic: `pip install "aiospanner[alembic]"`. The dialect registers `aiospanner.alembic.SpannerImpl` by itself; use Alembic's async `env.py` and see `docs/advanced/alembic.md` and `examples/alembic`. After DML a migration puts DDL in `op.get_context().autocommit_block()`.
- FastAPI: `pip install "aiospanner[fastapi]"`. Open the resources in the lifespan with `spanner_lifespan(path)` or `spanner_resources(app, path)`, take `Session`, `Reader`, `Spanner` or `Resources` in routes, and call `register_error_handlers(app)` (a `ProgrammingError` is a 500 unless you pass `programming_error_status=400`). See `docs/advanced/fastapi.md` and `examples/fastapi`. The package reads no settings and creates no tables.

## Choose the API

| Job | Use |
|---|---|
| App queries and writes with models | SQLAlchemy: `create_async_engine` + `AsyncSession` |
| Read-modify-write that must be correct under concurrency | `run_transaction(sessions, fn)` |
| Reads only | An engine derived with `engine.execution_options(read_only=True)` |
| Load or delete many rows | `Database.insert_or_update`, `Database.delete` (mutations, split under limits) |
| `UPDATE` or `DELETE` over a whole table | `Database.execute_partitioned_dml`, or `autocommit_dml_mode="partitioned_non_atomic"` |
| Schema changes outside SQLAlchemy | `Database.update_ddl([...])` |
| Versioned schema migrations | Alembic with `aiospanner[alembic]`: `docs/advanced/alembic.md` |
| A FastAPI app on Spanner | `aiospanner.fastapi` with `aiospanner[fastapi]`: `docs/advanced/fastapi.md` |
| Nearest neighbors, exact | `order_by(cosine_distance(Model.embedding, query)).limit(k)` |
| Nearest neighbors, approximate | `force_index(select(...).order_by(approx_cosine_distance(..., num_leaves_to_search=n)).limit(k), Model.__table__, "index_name")` |
| Query or declare a Spanner Graph | `gql()` and `graph_table()` for queries, `PropertyGraph` for the schema: `docs/tutorial/graph-queries.md`, `docs/tutorial/graph-schema.md` |
| Tests | `pytest_plugins = ["aiospanner.testing.pytest_plugin"]` and the `spanner_database_path` fixture |

## Rules

1. **Wrap every read-write unit of work in `run_transaction`.** Spanner aborts transactions on lock conflicts and expects a full retry. The function must not commit, roll back, or have side effects outside the database, because it can run more than once. [Transactions and retries](tutorial/transactions.md)
2. **Read on a read-only engine.** A default connection is a read-write transaction whose reads take locks, even for `SELECT`. Use `engine.execution_options(read_only=True)` for reads. It rejects DML and DDL to catch mistakes, but it is not access control: restrict writes with IAM or `database_role`. [Read-only and stale reads](tutorial/reads.md)
3. **One engine per process, created inside the running event loop, disposed at shutdown.** Create it in the framework's startup hook (`lifespan`), never share it across event loops or threads that run their own loop. [Async and Spanner](learn/async.md)
4. **One `AsyncSession` per task.** Never share a session between concurrent tasks.
5. **Leave `pool_pre_ping` off and size the pool to the concurrency you expect.** Connections share one client; the pool only limits concurrent transactions. [Engine and pool options](advanced/engine-options.md)
6. **Never mix DDL and DML in one transaction.** Commit the DML first. `metadata.create_all` belongs in its own `engine.begin()` block. [Models and tables](tutorial/models.md)
7. **Prefer UUID primary keys generated in Python** (`default=uuid.uuid4`). They avoid hotspots and let SQLAlchemy insert many rows in one statement.
8. **Declare vectors with `Vector(n)`.** Bind lists, tuples or numpy arrays; the column type makes them `ARRAY<FLOAT32>`. In raw data API SQL, pass `param_types={"q": param_types.Array(param_types.FLOAT32)}`, because a Python float list is sent as `ARRAY<FLOAT64>` and rejected. [Vector search](tutorial/vector-search.md)
9. **Filter `NULL` embeddings** with `.where(Model.embedding.is_not(None))` in every vector search on a nullable column.
10. **ANN queries have one shape**: the `approx_*` function matching the index's distance type is the only `ORDER BY` key, not wrapped in another expression, with a `LIMIT`, exactly one of `num_leaves_to_search` or `pct_leaves_to_search`, and `force_index` naming the vector index. [Vector indexes](tutorial/vector-indexes.md)
11. **Bind every value; never build SQL text from untrusted input.** Use SQLAlchemy expressions, or `@name` parameters in data API and DB-API SQL. These APIs run their SQL as written: `sqlalchemy.text()`, `literal_column()`, `Select.with_hint()`, `statement_hint()`, `Database.execute()`, `stream()`, `execute_partitioned_dml()`, `update_ddl()`, the `execute_sql()`/`execute_update()`/`batch_update()` methods of data API transactions, and `cursor.execute()`/`executemany()`. Parameters cannot hold table or column names: check a user-supplied name against a fixed allow-list. [SECURITY.md](https://github.com/dammianhr/aiospanner/blob/main/SECURITY.md)
12. **Mutation writes are not atomic as a whole** when they split into several commits. Pass `atomic=True` to require one commit, and use `insert_or_update` for loads you may need to rerun. [Bulk writes with the data API](tutorial/data-api.md)
13. **`batch_write` can apply a group twice.** Use `insert_or_update` or `replace` in it, never `insert`.
14. **Partitioned DML must be idempotent.** It can apply the statement to a row more than once.
15. **Write GQL with `gql()`, never with `text()`.** SQLAlchemy reads the colons of `(:Person)` and `-[:Owns]->` as bind parameters. `gql()` takes `@name` parameters and escapes the rest; `graph_table()` puts a graph query in a `FROM` clause; `quote_identifier()` quotes a label or graph name chosen at run time. Return nodes and edges with `SAFE_TO_JSON`. [Graph queries](tutorial/graph-queries.md)
16. **Declare graphs with `PropertyGraph`, and drop them before their tables.** `metadata.drop_all()` does; a lone `table.drop()`, `RENAME` or `DROP COLUMN` of something a graph uses is rejected by Cloud Spanner and aborts the emulator. [Graph schema](tutorial/graph-schema.md); in a migration `op.drop_property_graph()` goes before the table operation, and the guards of `op.drop_table`, `op.drop_column` and `op.alter_column` refuse the rest. [Alembic](advanced/alembic.md#property-graphs)

## Errors and what they mean

| You see | Cause | Fix |
|---|---|---|
| `sqlalchemy.exc.OperationalError` wrapping `TransactionAbortedError` | Spanner aborted the transaction | Run the unit of work through `run_transaction` |
| `ProgrammingError` about DDL after DML | DDL in a transaction that already wrote | Commit the writes, then run the DDL in its own transaction |
| `ProgrammingError` on `INSERT`/`UPDATE` or DDL | The connection is read-only | Write and change the schema through the default engine, not the `read_only=True` one |
| `Value has type ARRAY<FLOAT64> which cannot be inserted into column ...` | A float list sent without the column type | Use a `Vector` column, or declare `param_types` in the data API |
| `A value is required for bind parameter 'Person'` | GQL with a label or an edge type in `text()` | Build the statement with `gql()` |
| `InvalidVectorQueryError` | Wrong vector length, zero vector in a cosine distance, NaN, or wrong search options | Fix the query vector or the arguments |
| `sqlalchemy.exc.CompileError` on `CREATE VECTOR INDEX` | Invalid vector index options | See the rules in [Vector indexes](tutorial/vector-indexes.md) |
| `ProgrammingError` on an `approx_*` query | The query breaks the ANN shape rules | Follow rule 10 |
| `OperationalError` at startup mentioning credentials | No Application Default Credentials | Run `gcloud auth application-default login`, pass `credentials`, or set `SPANNER_EMULATOR_HOST` |
| `ConfigurationError` when the backend opens, about `SPANNER_EMULATOR_HOST` | The variable is set but `emulator_host` is not, or they differ | Unset the variable to reach Cloud Spanner, or make both name the same emulator |
| `IntegrityError` with `partial_result` | A split mutation write failed part way | Rerun the load with `insert_or_update` |

[Errors](advanced/errors.md) has the full hierarchy, and [Troubleshoot an error](how-to/troubleshooting.md) maps a message to the page that explains it.

## Canonical snippets

An app engine, its session factories and a retried write:

```python
engine = create_async_engine(url, pool_size=20, max_overflow=20)
sessions = async_sessionmaker(engine, expire_on_commit=False)
read_sessions = async_sessionmaker(engine.execution_options(read_only=True), expire_on_commit=False)


async def rename(session: AsyncSession) -> None:
    singer = await session.get(Singer, singer_id)
    singer.name = "Ada Lovelace"


await run_transaction(sessions, rename)
```

A test against the emulator:

```python
# conftest.py
pytest_plugins = ["aiospanner.testing.pytest_plugin"]

# test_singers.py
import pytest

pytestmark = pytest.mark.integration


async def test_insert(spanner_database_path):
    engine = create_async_engine(f"spanner+aiospanner:///{spanner_database_path}")
    ...
```

The [tutorial](tutorial/index.md) has complete, tested versions of each.
