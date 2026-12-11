"""Spanner Graph features the emulator cannot show, on a real Enterprise instance.

What the emulator rejects or does not implement is checked here against Cloud Spanner:

* graph algorithms (preview): ``EXPORT DATA ... AS GRAPH ... CALL PageRank(...)`` writes the
  result into a table, and only runs outside a read-write transaction;
* ``RETURN n`` inside ``GRAPH_TABLE``, with the element's properties selected outside it;
* views as graph elements: the ``KEY`` they need, the key validation and its option;
* named schemas, which Cloud accepts and the library does not support yet;
* fine-grained access control: a role needs ``SELECT`` on the input tables, and
  ``spanner_info_reader`` to see the graphs through ``INFORMATION_SCHEMA``.

Graph algorithms need the ``spanner.databases.runGraphAlgorithms`` permission
(``roles/spanner.graphIntelligenceUser``); without it those tests skip.
"""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from google.api_core import exceptions as gexc
from sqlalchemy import BigInteger, Column, MetaData, String, Table, exc, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner import Database, DatabasePath, IntegrityError, ProgrammingError
from aiospanner.alembic.graphs import declared_signature, reflected_signature
from aiospanner.sqlalchemy import EdgeTable, NodeReference, NodeTable, PropertyGraph
from aiospanner.sqlalchemy.property_graph import CreatePropertyGraph, DropPropertyGraph

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]
CloudDatabaseFactory = Callable[..., Awaitable[DatabasePath]]
Opener = Callable[..., AbstractAsyncContextManager[Database]]
_NAMES = itertools.count(1)

SCHEMA = [
    "CREATE TABLE Account (id INT64 NOT NULL, nick STRING(100), kind STRING(20),"
    " page_rank FLOAT64, cluster INT64) PRIMARY KEY (id)",
    # Algorithms need an edge table interleaved in its source node table, with a foreign key
    # to its destination node table.
    "CREATE TABLE Transfer (id INT64 NOT NULL, to_id INT64 NOT NULL, amount FLOAT64,"
    " FOREIGN KEY (to_id) REFERENCES Account (id)) PRIMARY KEY (id, to_id),"
    " INTERLEAVE IN PARENT Account",
    "CREATE VIEW AccountView SQL SECURITY INVOKER AS SELECT a.id, a.nick FROM Account a",
    "CREATE VIEW AccountJoin SQL SECURITY INVOKER AS"
    " SELECT a.id, t.amount FROM Account a JOIN Transfer t ON t.id = a.id",
    "CREATE ROLE reader",
    "CREATE ROLE nobody",
    "CREATE ROLE info",
]
GRANTS = [
    "GRANT SELECT ON TABLE Account, Transfer TO ROLE reader",
    "GRANT SELECT ON TABLE Account, Transfer TO ROLE info",
    "GRANT ROLE spanner_info_reader TO ROLE info",
]
GRAPH = (
    "CREATE PROPERTY GRAPH g NODE TABLES (Account) EDGE TABLES ("
    "Transfer SOURCE KEY (id) REFERENCES Account (id)"
    " DESTINATION KEY (to_id) REFERENCES Account (id) LABEL Transfers)"
)
ACCOUNTS = [(1, "a", "x"), (2, "b", "x"), (3, "c", "y")]
TRANSFERS = [(1, 2, 10.0), (2, 3, 20.0), (3, 1, 5.0)]
"""Three accounts in a cycle: every PageRank score is the same, and they are one component."""

EXPORT = (
    'EXPORT DATA OPTIONS (format = "CLOUD_SPANNER", table = "Account",'
    " write_mode = 'update_ignore_all') AS GRAPH g CALL {call}"
    "(node_labels => ['Account'], edge_labels => ['Transfers']) YIELD node, {out}"
    " RETURN node.id AS id, {out} AS {column}"
)
PAGE_RANK = EXPORT.format(call="PageRank", out="score", column="page_rank")
COMPONENTS = EXPORT.format(call="WeaklyConnectedComponents", out="cluster", column="cluster")


@pytest_asyncio.fixture(scope="module")
async def path(
    cloud_database_factory: CloudDatabaseFactory, open_cloud_database: Opener
) -> DatabasePath:
    path = await cloud_database_factory(SCHEMA)
    async with open_cloud_database(path, "native") as admin:
        await admin.insert("Account", ["id", "nick", "kind"], ACCOUNTS)
        await admin.insert("Transfer", ["id", "to_id", "amount"], TRANSFERS)
        await admin.update_ddl([*GRANTS, GRAPH])
    return path


def engine_url(path: DatabasePath, backend: str = "native", **query: str) -> str:
    extra = "".join(f"&{key}={value}" for key, value in query.items())
    return f"spanner+aiospanner:///{path}?backend={backend}{extra}"


def _skip_without_permission(error: ProgrammingError) -> None:
    if isinstance(error.__cause__, gexc.PermissionDenied):
        pytest.skip("graph algorithms need spanner.databases.runGraphAlgorithms")


async def run_algorithm(db: Database, statement: str) -> None:
    try:
        await db.execute(statement)
    except ProgrammingError as error:
        _skip_without_permission(error)
        raise


async def reset_scores(db: Database) -> None:
    async with db.transaction() as txn:
        await txn.execute_update("UPDATE Account SET page_rank = NULL, cluster = NULL WHERE TRUE")


# --- graph algorithms --------------------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
async def test_pagerank_and_components_write_into_the_table(
    backend: str, path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, backend) as db:
        await reset_scores(db)
        await run_algorithm(db, PAGE_RANK)
        await run_algorithm(db, COMPONENTS)
        rows = (await db.execute("SELECT id, page_rank, cluster FROM Account ORDER BY id")).rows
    assert [row[0] for row in rows] == [1, 2, 3]
    assert [row[1] for row in rows] == pytest.approx([1 / 3] * 3, abs=0.01)
    assert len({row[2] for row in rows}) == 1


@pytest.mark.parametrize("backend", BACKENDS)
async def test_an_algorithm_outside_export_data_is_rejected(
    backend: str, path: DatabasePath, open_cloud_database: Opener
) -> None:
    call = (
        "GRAPH g CALL PageRank(node_labels => ['Account'], edge_labels => ['Transfers'])"
        " YIELD node, score RETURN node.id AS id, score"
    )
    async with open_cloud_database(path, backend) as db:
        with pytest.raises(ProgrammingError, match="EXPORT DATA"):
            await db.execute(call)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_an_algorithm_cannot_run_in_a_read_write_transaction(
    backend: str, path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, backend) as db:
        with pytest.raises(ProgrammingError, match="write transaction"):
            async with db.transaction() as txn:
                await txn.execute_update(PAGE_RANK)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_the_default_sqlalchemy_connection_is_a_write_transaction(
    backend: str, path: DatabasePath
) -> None:
    engine = create_async_engine(engine_url(path, backend))
    try:
        with pytest.raises(exc.ProgrammingError, match="write transaction"):
            async with engine.connect() as conn:
                await conn.execute(text(PAGE_RANK))
    finally:
        await engine.dispose()


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("option", [{"read_only": True}, {"isolation_level": "AUTOCOMMIT"}])
async def test_an_algorithm_runs_on_a_read_only_or_autocommit_connection(
    backend: str, option: dict[str, Any], path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, backend) as db:
        await reset_scores(db)
    engine = create_async_engine(engine_url(path, backend))
    try:
        try:
            async with engine.execution_options(**option).connect() as conn:
                await conn.execute(text(PAGE_RANK))
        except exc.ProgrammingError as error:
            if isinstance(getattr(error.orig, "__cause__", None), gexc.PermissionDenied):
                pytest.skip("graph algorithms need spanner.databases.runGraphAlgorithms")
            raise
    finally:
        await engine.dispose()
    async with open_cloud_database(path, backend) as db:
        scores = (await db.execute("SELECT page_rank FROM Account ORDER BY id")).rows
    assert [row[0] for row in scores] == pytest.approx([1 / 3] * 3, abs=0.01)


# --- RETURN n inside GRAPH_TABLE -----------------------------------------------------------


async def test_graph_table_returns_an_element_and_the_query_selects_its_properties(
    path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, "native") as db:
        plain = await db.execute(
            "SELECT n.nick, n.id FROM GRAPH_TABLE(g MATCH (n:Account) RETURN n) ORDER BY n.id"
        )
        aliased = await db.execute(
            "SELECT gt.n.nick FROM GRAPH_TABLE(g MATCH (n:Account) RETURN n) AS gt"
            " ORDER BY gt.n.nick"
        )
        filtered = await db.execute(
            "SELECT n.id FROM GRAPH_TABLE(g MATCH (n:Account) RETURN n)"
            " WHERE n.kind = 'x' ORDER BY n.id"
        )
        as_json = await db.execute(
            "SELECT SAFE_TO_JSON(n) FROM GRAPH_TABLE(g MATCH (n:Account) RETURN n)"
        )
    assert plain.rows == [("a", 1), ("b", 2), ("c", 3)]
    assert aliased.rows == [("a",), ("b",), ("c",)]
    assert filtered.rows == [(1,), (2,)]
    assert sorted(row[0]["properties"]["nick"] for row in as_json.rows) == ["a", "b", "c"]


async def test_a_bare_graph_element_cannot_be_selected(
    path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, "native") as db:
        with pytest.raises(ProgrammingError, match="GRAPH_ELEMENT"):
            await db.execute("SELECT n FROM GRAPH_TABLE(g MATCH (n:Account) RETURN n)")


# --- views as elements ---------------------------------------------------------------------


@pytest_asyncio.fixture(scope="module")
async def engine(path: DatabasePath) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(engine_url(path))
    yield engine
    await engine.dispose()


def _graph_changes(conn: Any, metadata: MetaData, name: str) -> list[str]:
    """What autogenerate finds about the graph ``name`` between its metadata and the database."""
    context = MigrationContext.configure(conn, opts={"compare_type": True})
    found: list[str] = []

    def flatten(items: list[Any]) -> None:
        for item in items:
            if isinstance(item, list):
                flatten(item)
            elif "property_graph" in str(item[0]) and f"'{name}'" in str(item[1:]):
                found.append(str(item[0]))

    flatten(compare_metadata(context, metadata))
    return found


async def test_a_view_element_matches_its_declaration(engine: AsyncEngine) -> None:
    metadata = MetaData()
    view = Table("AccountView", metadata, Column("id", BigInteger), Column("nick", String(100)))
    name = f"view_{next(_NAMES)}"
    graph = PropertyGraph(name, metadata, [NodeTable(view, key=["id"])])
    async with engine.begin() as conn:
        await conn.execute(CreatePropertyGraph(graph))
    try:
        async with engine.connect() as conn:
            graphs = await conn.run_sync(lambda sync: sync.dialect.get_property_graphs(sync))
            reflected = next(item for item in graphs if item["name"] == name)
            assert declared_signature(graph) == reflected_signature(reflected)
            assert await conn.run_sync(lambda sync: _graph_changes(sync, metadata, name)) == []
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropPropertyGraph(name, if_exists=True))


async def test_a_view_needs_a_key(path: DatabasePath, open_cloud_database: Opener) -> None:
    async with open_cloud_database(path, "native") as db:
        with pytest.raises(ProgrammingError, match="explicitly defined"):
            await db.update_ddl(["CREATE PROPERTY GRAPH view_nokey NODE TABLES (AccountView)"])


async def test_a_view_whose_key_is_not_provably_unique_needs_the_option(
    path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, "native") as db:
        with pytest.raises(IntegrityError, match="cannot verify"):
            await db.update_ddl(
                ["CREATE PROPERTY GRAPH view_join NODE TABLES (AccountJoin KEY (id))"]
            )
        await db.update_ddl(
            [
                "CREATE PROPERTY GRAPH view_join NODE TABLES (AccountJoin KEY (id))"
                " OPTIONS (validate_element_key_uniqueness = false)"
            ]
        )
        await db.update_ddl(["DROP PROPERTY GRAPH view_join"])


async def test_a_view_cannot_be_dropped_while_a_graph_uses_it(
    path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, "native") as db:
        await db.update_ddl(["CREATE PROPERTY GRAPH view_used NODE TABLES (AccountView KEY (id))"])
        try:
            with pytest.raises(ProgrammingError, match="dependent property_graphs"):
                await db.update_ddl(["DROP VIEW AccountView"])
        finally:
            await db.update_ddl(["DROP PROPERTY GRAPH view_used"])


# --- fine-grained access control -----------------------------------------------------------


def _declared_g() -> MetaData:
    metadata = MetaData()
    account = Table(
        "Account", metadata, Column("id", BigInteger, primary_key=True, autoincrement=False)
    )
    transfer = Table(
        "Transfer",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("to_id", BigInteger, primary_key=True, autoincrement=False),
    )
    PropertyGraph(
        "g",
        metadata,
        [NodeTable(account)],
        [
            EdgeTable(
                transfer,
                source=NodeReference("Account", ("id",)),
                destination=NodeReference("Account", ("to_id",), ("id",)),
            )
        ],
    )
    return metadata


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_role_with_select_on_the_input_tables_queries_the_graph(
    backend: str, path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, backend, database_role="reader") as db:
        gql = await db.execute("GRAPH g MATCH (n:Account) RETURN n.id AS id ORDER BY id")
        table = await db.execute(
            "SELECT id FROM GRAPH_TABLE(g MATCH (n:Account) RETURN n.id AS id)"
        )
    assert gql.rows == [(1,), (2,), (3,)]
    assert sorted(table.rows) == [(1,), (2,), (3,)]


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_role_without_privileges_cannot_query_the_graph(
    backend: str, path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, backend, database_role="nobody") as db:
        with pytest.raises(ProgrammingError) as denied:
            await db.execute("GRAPH g MATCH (n:Account) RETURN n.id AS id")
    assert isinstance(denied.value.__cause__, gexc.PermissionDenied), repr(denied.value.__cause__)


async def test_there_is_no_privilege_on_a_property_graph(
    path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(path, "native") as db:
        with pytest.raises(ProgrammingError, match="PROPERTY"):
            await db.update_ddl(["GRANT SELECT ON PROPERTY GRAPH g TO ROLE reader"])


async def test_a_role_sees_the_graphs_only_with_spanner_info_reader(path: DatabasePath) -> None:
    seen: dict[str, tuple[list[str], list[str], list[str]]] = {}
    for role in ("reader", "info"):
        engine = create_async_engine(engine_url(path, database_role=role))
        try:
            async with engine.connect() as conn:
                names = await conn.run_sync(
                    lambda sync: [item["name"] for item in sync.dialect.get_property_graphs(sync)]
                )
                declared = await conn.run_sync(
                    lambda sync: _graph_changes(sync, _declared_g(), "g")
                )
                empty = await conn.run_sync(lambda sync: _graph_changes(sync, MetaData(), "g"))
        finally:
            await engine.dispose()
        seen[role] = (names, declared, empty)
    # Without the role the graph is invisible: a declared graph looks missing, and nothing
    # suggests removing it.
    assert seen["reader"][0] == []
    assert "add_property_graph" in seen["reader"][1]
    assert seen["reader"][2] == []
    # With it, reflection lists the graph and autogenerate knows it exists.
    assert seen["info"][0] == ["g"]
    assert seen["info"][2] == ["remove_property_graph"]


# --- named schemas -------------------------------------------------------------------------


@pytest_asyncio.fixture(scope="module")
async def schema_path(
    cloud_database_factory: CloudDatabaseFactory, open_cloud_database: Opener
) -> DatabasePath:
    path = await cloud_database_factory(
        ["CREATE TABLE Person (id INT64 NOT NULL, name STRING(50)) PRIMARY KEY (id)"]
    )
    async with open_cloud_database(path, "native") as admin:
        await admin.update_ddl(
            [
                "CREATE SCHEMA sch1",
                "CREATE TABLE sch1.Thing (id INT64 NOT NULL, label STRING(50)) PRIMARY KEY (id)",
                "CREATE PROPERTY GRAPH sch1.named NODE TABLES (sch1.Thing)",
                "CREATE PROPERTY GRAPH plain NODE TABLES (Person)",
            ]
        )
    return path


async def test_cloud_accepts_a_graph_in_a_named_schema(
    schema_path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(schema_path, "native") as db:
        rows = await db.execute(
            "SELECT PROPERTY_GRAPH_SCHEMA, PROPERTY_GRAPH_NAME FROM"
            " INFORMATION_SCHEMA.PROPERTY_GRAPHS ORDER BY PROPERTY_GRAPH_NAME"
        )
        queried = await db.execute("GRAPH sch1.named MATCH (t:Thing) RETURN t.id AS id")
    assert rows.rows == [("sch1", "named"), ("", "plain")]
    assert queried.rows == []


async def test_reflection_and_autogenerate_leave_a_named_schema_alone(
    schema_path: DatabasePath,
) -> None:
    metadata = MetaData()
    person = Table(
        "Person",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("name", String(50)),
    )
    PropertyGraph("plain", metadata, [NodeTable(person)])
    engine = create_async_engine(engine_url(schema_path))
    try:
        async with engine.connect() as conn:
            names = await conn.run_sync(
                lambda sync: [item["name"] for item in sync.dialect.get_property_graphs(sync)]
            )
            changes = await conn.run_sync(
                lambda sync: (
                    _graph_changes(sync, metadata, "named")
                    + _graph_changes(sync, metadata, "plain")
                )
            )
    finally:
        await engine.dispose()
    assert names == ["plain"]
    assert changes == []


def test_the_library_does_not_support_a_table_of_a_named_schema() -> None:
    metadata = MetaData()
    thing = Table("Thing", metadata, Column("id", BigInteger, primary_key=True), schema="sch1")
    with pytest.raises(exc.ArgumentError, match="named schema"):
        PropertyGraph("named", metadata, [NodeTable(thing)])
