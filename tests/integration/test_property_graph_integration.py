"""Property graph schema objects against the emulator, on both backends.

The graphs of ``GRAPHS`` are the DDL forms of ``test_graph_contract.py``,
declared with the schema objects. Spanner's own description of each one has to
equal the one recorded for the raw DDL, so the rendered DDL means the same.

Never drop a table, or a column, that a graph uses: the emulator aborts (see
``test_graph_contract.py``). ``drop_all()`` is safe because it drops the graphs
first; a database is dropped whole.
"""

from __future__ import annotations

import copy
import json
import pathlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    MetaData,
    String,
    Table,
    func,
    insert,
    inspect,
    text,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner.sqlalchemy import (
    AllColumns,
    CreatePropertyGraph,
    DefaultLabel,
    DropPropertyGraph,
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    NoProperties,
    Properties,
    PropertyGraph,
    gql,
)

pytestmark = pytest.mark.integration

FIXTURE = pathlib.Path(__file__).parent.parent / "fixtures" / "property_graphs.json"
METADATA_SQL = (
    "SELECT PROPERTY_GRAPH_METADATA_JSON FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS"
    " WHERE PROPERTY_GRAPH_NAME = @name"
)


def declare(metadata: MetaData) -> dict[str, Table]:
    """The tables of ``test_graph_contract.py``."""
    return {
        "Person": Table(
            "Person",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("name", String(100)),
            Column("age", BigInteger),
            Column("kind", String(20)),
            Column("props", JSON),
        ),
        "Account": Table(
            "Account",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("nick", String(100)),
            Column("blocked", Boolean),
            Column("create_time", DateTime),
        ),
        "PersonOwnAccount": Table(
            "PersonOwnAccount",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("account_id", BigInteger, primary_key=True, autoincrement=False),
            Column("since", BigInteger),
        ),
        "Transfer": Table(
            "Transfer",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("to_id", BigInteger, primary_key=True, autoincrement=False),
            Column("amount", Float),
            Column("note", String(100)),
        ),
    }


def own_edge(owns: Table, person: str = "Person", account: str = "Account", **kw: Any) -> EdgeTable:
    return EdgeTable(
        owns,
        key=["id", "account_id"],
        source=NodeReference(person, ["id"], ["id"]),
        destination=NodeReference(account, ["account_id"], ["id"]),
        **kw,
    )


def define(metadata: MetaData) -> dict[str, PropertyGraph]:
    t = declare(metadata)
    person, account, owns = t["Person"], t["Account"], t["PersonOwnAccount"]
    return {
        "g_min": PropertyGraph(
            "g_min", metadata, [NodeTable(person), NodeTable(account)], [own_edge(owns)]
        ),
        "g_nonodecols": PropertyGraph(
            "g_nonodecols",
            metadata,
            [NodeTable(person), NodeTable(account)],
            [
                EdgeTable(
                    owns,
                    source=NodeReference("Person", ["id"]),
                    destination=NodeReference("Account", ["account_id"]),
                )
            ],
        ),
        "g_alias": PropertyGraph(
            "g_alias",
            metadata,
            [
                NodeTable(
                    person,
                    alias="P",
                    key=["id"],
                    labels=[GraphLabel("Human", Properties("name", "age"))],
                ),
                NodeTable(
                    account, alias="A", labels=[DefaultLabel(AllColumns(except_=["create_time"]))]
                ),
            ],
            [
                own_edge(
                    owns,
                    "P",
                    "A",
                    alias="Owns",
                    labels=[GraphLabel("Owns", Properties("since"))],
                )
            ],
        ),
        "g_noprops": PropertyGraph(
            "g_noprops", metadata, [NodeTable(person, properties=NoProperties())]
        ),
        "g_expr": PropertyGraph(
            "g_expr",
            metadata,
            [
                NodeTable(
                    person,
                    properties=Properties(
                        "id",
                        shout=func.CONCAT(person.c.name, "!"),
                        next_age=person.c.age + 1,
                    ),
                )
            ],
        ),
        "g_dyn": PropertyGraph(
            "g_dyn",
            metadata,
            [NodeTable(person, dynamic_label="kind", dynamic_properties="props")],
        ),
        "g_dup2": PropertyGraph(
            "g_dup2",
            metadata,
            [
                NodeTable(person, alias="A1", labels=[GraphLabel("A")]),
                NodeTable(person, alias="A2", labels=[GraphLabel("B")]),
            ],
        ),
        "Group": PropertyGraph("Group", metadata, [NodeTable(person, alias="Order")]),
        "g_opts": PropertyGraph(
            "g_opts",
            metadata,
            [NodeTable(person)],
            validate_element_key_uniqueness=True,
            allow_view_with_volatile_column=False,
        ),
    }


def normalized(metadata: dict[str, Any]) -> dict[str, Any]:
    """Sort what Spanner returns in no stable order (see ADR-0006)."""
    result = copy.deepcopy(metadata)
    for kind in ("nodeTables", "edgeTables"):
        for table in result.get(kind, []):
            table["labelNames"].sort()
            table.get("propertyDefinitions", []).sort(key=lambda p: p["propertyDeclarationName"])
            for definition in table.get("propertyDefinitions", []):
                # SQLAlchemy renders function names in lower case; SQL does not care.
                definition["valueExpressionSql"] = definition["valueExpressionSql"].lower()
        result.get(kind, []).sort(key=lambda t: (t["name"], t["labelNames"]))
    for label in result.get("labels", []):
        label.get("propertyDeclarationNames", []).sort()
    result.get("labels", []).sort(key=lambda label: label["name"])
    result.get("propertyDeclarations", []).sort(key=lambda p: p["name"])
    return result


@pytest_asyncio.fixture(scope="module", loop_scope="session", params=["native", "threaded"])
async def engine(
    request: pytest.FixtureRequest, spanner_database_factory
) -> AsyncIterator[AsyncEngine]:
    """A database per backend where ``create_all`` created every table and graph."""
    path = await spanner_database_factory()
    engine = create_async_engine(f"spanner+aiospanner:///{path}?backend={request.param}")
    metadata = MetaData()
    define(metadata)
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    yield engine
    await engine.dispose()


async def graph_json(engine: AsyncEngine, name: str) -> dict[str, Any]:
    async with engine.connect() as conn:
        found = await conn.exec_driver_sql(METADATA_SQL, {"name": name})
        return found.scalar_one()  # type: ignore[no-any-return]


@pytest.mark.parametrize("name", sorted(json.loads(FIXTURE.read_text())))
async def test_a_declared_graph_means_what_the_raw_ddl_means(
    engine: AsyncEngine, name: str
) -> None:
    recorded = json.loads(FIXTURE.read_text())[name]
    assert normalized(await graph_json(engine, name)) == normalized(recorded)


async def test_graph_options_are_applied(engine: AsyncEngine) -> None:
    live = await graph_json(engine, "g_opts")
    assert live["name"] == "g_opts"
    assert [t["baseTableName"] for t in live["nodeTables"]] == ["Person"]


async def test_a_declared_graph_answers_queries(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO Person (id, name) VALUES (1, 'Ana')"),
        )
        await conn.execute(text("INSERT INTO Account (id, nick) VALUES (10, 'main')"))
        await conn.execute(text("INSERT INTO PersonOwnAccount (id, account_id) VALUES (1, 10)"))
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                gql(
                    "GRAPH g_min MATCH (p:Person {id: @id})-[:PersonOwnAccount]->(a:Account) RETURN a.nick AS nick",
                    id=1,
                )
            )
        ).all()
    assert rows == [("main",)]


async def test_graphs_are_not_tables_for_reflection(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        names = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
    assert {"Person", "Account", "PersonOwnAccount", "Transfer"} <= set(names)
    assert not {"g_min", "Group", "g_dyn"} & set(names)


# --- create_all and drop_all ------------------------------------------------------------


@pytest_asyncio.fixture(params=["native", "threaded"])
async def fresh(
    request: pytest.FixtureRequest, spanner_database_path
) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        f"spanner+aiospanner:///{spanner_database_path}?backend={request.param}"
    )
    yield engine
    await engine.dispose()


async def graph_names(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as conn:
        result = await conn.exec_driver_sql(
            "SELECT PROPERTY_GRAPH_NAME FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS"
        )
        return sorted(name for (name,) in result)


async def table_names(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as conn:
        return sorted(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))


async def test_create_all_twice_is_idempotent(fresh: AsyncEngine) -> None:
    metadata = MetaData()
    define(metadata)
    for _ in range(2):
        async with fresh.begin() as conn:
            await conn.run_sync(metadata.create_all)
    assert await graph_names(fresh) == sorted(metadata.info["aiospanner.property_graphs"])


async def test_create_all_creates_a_graph_added_to_tables_that_exist(fresh: AsyncEngine) -> None:
    tables_only = MetaData()
    declare(tables_only)
    async with fresh.begin() as conn:
        await conn.run_sync(tables_only.create_all)
    assert await graph_names(fresh) == []

    with_graph = MetaData()
    t = declare(with_graph)
    PropertyGraph("late", with_graph, [NodeTable(t["Person"]), NodeTable(t["Account"])])
    async with fresh.begin() as conn:
        await conn.run_sync(with_graph.create_all)
    assert await graph_names(fresh) == ["late"]


async def test_create_all_without_checkfirst_needs_the_tables(fresh: AsyncEngine) -> None:
    metadata = MetaData()
    t = declare(metadata)
    PropertyGraph("g", metadata, [NodeTable(t["Person"])])
    async with fresh.begin() as conn:
        await conn.run_sync(lambda sync: metadata.create_all(sync, checkfirst=False))
    assert await graph_names(fresh) == ["g"]


async def test_drop_all_drops_the_graphs_and_the_tables(fresh: AsyncEngine) -> None:
    metadata = MetaData()
    define(metadata)
    async with fresh.begin() as conn:
        await conn.run_sync(metadata.create_all)
    assert await graph_names(fresh)

    async with fresh.begin() as conn:
        await conn.run_sync(metadata.drop_all)

    assert await graph_names(fresh) == []
    assert await table_names(fresh) == []


async def test_drop_all_of_a_graph_that_was_never_created(fresh: AsyncEngine) -> None:
    metadata = MetaData()
    define(metadata)
    tables_only = MetaData()
    declare(tables_only)
    async with fresh.begin() as conn:
        await conn.run_sync(tables_only.create_all)

    async with fresh.begin() as conn:
        await conn.run_sync(metadata.drop_all)  # IF EXISTS: the graphs are not there

    assert await table_names(fresh) == []


async def test_create_and_replace_a_graph_with_the_constructs(fresh: AsyncEngine) -> None:
    metadata = MetaData()
    t = declare(metadata)
    narrow = PropertyGraph("g", metadata, [NodeTable(t["Person"], properties=Properties("id"))])
    async with fresh.begin() as conn:
        await conn.run_sync(metadata.tables["Person"].create)
        await conn.execute(CreatePropertyGraph(narrow))
    first = await graph_json(fresh, "g")

    wide = PropertyGraph("g_wide", MetaData(), [NodeTable("Person")])
    async with fresh.begin() as conn:
        await conn.execute(CreatePropertyGraph(narrow, if_not_exists=True))  # no error: it exists
        await conn.execute(CreatePropertyGraph(wide, or_replace=True))
    assert [d["name"] for d in first["propertyDeclarations"]] == ["id"]
    assert await graph_names(fresh) == ["g", "g_wide"]

    async with fresh.begin() as conn:
        await conn.execute(DropPropertyGraph("g"))
        await conn.execute(DropPropertyGraph("g_wide"))
        await conn.execute(DropPropertyGraph("g_wide", if_exists=True))
    assert await graph_names(fresh) == []


async def test_insert_into_declared_tables_still_works(fresh: AsyncEngine) -> None:
    metadata = MetaData()
    define(metadata)
    t = metadata.tables
    async with fresh.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.execute(insert(t["Person"]), [{"id": 1, "name": "Ana", "age": 30}])
        count = (await conn.execute(text("SELECT COUNT(*) FROM Person"))).scalar_one()
    assert count == 1
