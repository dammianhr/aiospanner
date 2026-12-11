"""Reflecting property graphs from the emulator, on both backends.

The graphs are the DDL forms of ``test_graph_contract.py``. Each one is reflected,
rebuilt with ``PropertyGraph.from_reflected()``, created again under another name
and reflected again: the two descriptions must be equal, so a rebuilt graph means
what the original meant.

Never drop a table, or a column, that a graph uses: the emulator aborts (see
``test_graph_contract.py``). A database is dropped whole.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner.sqlalchemy import (
    CreatePropertyGraph,
    NoSuchPropertyGraphError,
    PropertyGraph,
    parse_property_graph,
)

pytestmark = pytest.mark.integration

FIXTURES = json.loads(
    (pathlib.Path(__file__).parent.parent / "fixtures" / "property_graphs.json").read_text()
)

TABLES = [
    "CREATE TABLE Person (id INT64 NOT NULL, name STRING(100), age INT64, kind STRING(20),"
    " props JSON) PRIMARY KEY (id)",
    "CREATE TABLE Account (id INT64 NOT NULL, nick STRING(100), blocked BOOL,"
    " create_time TIMESTAMP) PRIMARY KEY (id)",
    "CREATE TABLE PersonOwnAccount (id INT64 NOT NULL, account_id INT64 NOT NULL,"
    " since INT64) PRIMARY KEY (id, account_id)",
]

# The forms the fixture records, as DDL text.
GRAPHS = {
    "g_min": (
        "CREATE PROPERTY GRAPH g_min NODE TABLES (Person, Account) EDGE TABLES ("
        "PersonOwnAccount KEY (id, account_id) SOURCE KEY (id) REFERENCES Person (id)"
        " DESTINATION KEY (account_id) REFERENCES Account (id))"
    ),
    "g_nonodecols": (
        "CREATE PROPERTY GRAPH g_nonodecols NODE TABLES (Person, Account) EDGE TABLES ("
        "PersonOwnAccount SOURCE KEY (id) REFERENCES Person"
        " DESTINATION KEY (account_id) REFERENCES Account)"
    ),
    "g_alias": (
        "CREATE PROPERTY GRAPH g_alias NODE TABLES ("
        "Person AS P KEY (id) LABEL Human PROPERTIES (name, age),"
        " Account AS A DEFAULT LABEL PROPERTIES ALL COLUMNS EXCEPT (create_time))"
        " EDGE TABLES (PersonOwnAccount AS Owns KEY (id, account_id)"
        " SOURCE KEY (id) REFERENCES P (id) DESTINATION KEY (account_id) REFERENCES A (id)"
        " LABEL Owns PROPERTIES (since))"
    ),
    "g_noprops": "CREATE PROPERTY GRAPH g_noprops NODE TABLES (Person NO PROPERTIES)",
    "g_expr": (
        "CREATE PROPERTY GRAPH g_expr NODE TABLES ("
        "Person PROPERTIES (CONCAT(name, '!') AS shout, age + 1 AS next_age, id))"
    ),
    "g_dyn": (
        "CREATE PROPERTY GRAPH g_dyn NODE TABLES ("
        "Person DYNAMIC LABEL (kind) DYNAMIC PROPERTIES (props))"
    ),
    "g_dup2": (
        "CREATE PROPERTY GRAPH g_dup2 NODE TABLES (Person AS A1 LABEL A, Person AS A2 LABEL B)"
    ),
    "Group": "CREATE PROPERTY GRAPH `Group` NODE TABLES (Person AS `Order`)",
}
assert set(GRAPHS) == set(FIXTURES)


@pytest_asyncio.fixture(scope="module", loop_scope="session", params=["native", "threaded"])
async def engine(
    request: pytest.FixtureRequest, spanner_database_factory
) -> AsyncIterator[AsyncEngine]:
    path = await spanner_database_factory(TABLES)
    engine = create_async_engine(f"spanner+aiospanner:///{path}?backend={request.param}")
    async with engine.begin() as conn:
        for ddl in GRAPHS.values():
            await conn.exec_driver_sql(ddl)
    yield engine
    await engine.dispose()


async def reflect(engine: AsyncEngine, name: str) -> Any:
    async with engine.connect() as conn:
        return await conn.run_sync(lambda sync: sync.dialect.get_property_graph(sync, name))


@pytest.mark.parametrize("name", sorted(GRAPHS))
async def test_a_graph_reflects_as_the_parser_reads_the_recorded_json(
    engine: AsyncEngine, name: str
) -> None:
    assert await reflect(engine, name) == parse_property_graph(name, FIXTURES[name])


@pytest.mark.parametrize("name", sorted(GRAPHS))
async def test_a_rebuilt_graph_means_what_the_original_meant(
    engine: AsyncEngine, name: str
) -> None:
    original = await reflect(engine, name)
    copy = PropertyGraph.from_reflected(original, name=f"copy_{name}")

    async with engine.begin() as conn:
        await conn.execute(CreatePropertyGraph(copy))
    again = await reflect(engine, f"copy_{name}")

    assert again == {**original, "name": f"copy_{name}"}


async def test_names_and_existence(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        names = await conn.run_sync(lambda sync: sync.dialect.get_property_graph_names(sync))
        has = await conn.run_sync(
            lambda sync: (
                sync.dialect.has_property_graph(sync, "g_min"),
                sync.dialect.has_property_graph(sync, "G_MIN"),
                sync.dialect.has_property_graph(sync, "Person"),
                sync.dialect.has_property_graph(sync, "missing"),
            )
        )
        tables = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
    assert set(GRAPHS) <= set(names)
    assert names == sorted(names)
    assert has == (True, True, False, False)
    assert not set(GRAPHS) & set(tables)


async def test_every_graph_is_listed(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        graphs = await conn.run_sync(lambda sync: sync.dialect.get_property_graphs(sync))
    by_name = {graph["name"]: graph for graph in graphs}
    for name in GRAPHS:
        assert by_name[name] == parse_property_graph(name, FIXTURES[name])


async def test_a_missing_graph_raises(engine: AsyncEngine) -> None:
    with pytest.raises(NoSuchPropertyGraphError):
        await reflect(engine, "missing")


async def test_the_name_is_matched_without_regard_to_case(engine: AsyncEngine) -> None:
    assert (await reflect(engine, "G_ALIAS"))["name"] == "g_alias"


async def test_a_postgresql_database_reflects_no_graphs(spanner_pg_database_path) -> None:
    engine = create_async_engine(
        f"spanner+aiospanner:///{spanner_pg_database_path}?dialect=postgresql"
    )
    try:
        async with engine.connect() as conn:
            names = await conn.run_sync(lambda sync: sync.dialect.get_property_graph_names(sync))
            graphs = await conn.run_sync(lambda sync: sync.dialect.get_property_graphs(sync))
            has = await conn.run_sync(lambda sync: sync.dialect.has_property_graph(sync, "g"))
    finally:
        await engine.dispose()
    assert (names, graphs, has) == ([], [], False)
