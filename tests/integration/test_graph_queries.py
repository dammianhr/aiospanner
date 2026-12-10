"""``gql()`` and ``graph_table()`` against a graph on the emulator, on both backends.

The graph is created with DDL text: the schema API of the library comes later.
GQL ``ORDER BY`` is not honored by the emulator (ADR-0006), so these tests sort in
Python, or in the SQL around ``GRAPH_TABLE``.

Never drop a table, or a column, that this graph uses: the emulator aborts (see
``test_graph_contract.py``). The database goes away whole, with its graph.
"""

import pytest
import pytest_asyncio
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    ForeignKey,
    MetaData,
    String,
    Table,
    bindparam,
    column,
    insert,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from aiospanner.sqlalchemy import FLOAT32, INT64, STRING, Vector, gql, graph_table, quote_identifier

pytestmark = pytest.mark.integration

metadata = MetaData()
person = Table(
    "Person",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("name", String(100)),
    Column("note", String(100)),
    Column("embedding", Vector(2)),
)
account = Table(
    "Account",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("nick", String(100)),
    Column("blocked", Boolean),
)
owns = Table(
    "PersonOwnAccount",
    metadata,
    Column("id", BigInteger, ForeignKey("Person.id"), primary_key=True, autoincrement=False),
    Column(
        "account_id", BigInteger, ForeignKey("Account.id"), primary_key=True, autoincrement=False
    ),
)
transfer = Table(
    "Transfer",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("to_id", BigInteger, primary_key=True, autoincrement=False),
)

GRAPHS = [
    "CREATE PROPERTY GRAPH FinGraph NODE TABLES (Person, Account) EDGE TABLES ("
    "PersonOwnAccount KEY (id, account_id) SOURCE KEY (id) REFERENCES Person (id)"
    " DESTINATION KEY (account_id) REFERENCES Account (id) LABEL Owns NO PROPERTIES,"
    "Transfer KEY (id, to_id) SOURCE KEY (id) REFERENCES Account (id)"
    " DESTINATION KEY (to_id) REFERENCES Account (id) LABEL Transfers NO PROPERTIES)",
    "CREATE PROPERTY GRAPH `Group` NODE TABLES (Person)",
]


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def database_path(spanner_database_factory):
    path = await spanner_database_factory()
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        for ddl in GRAPHS:
            await conn.exec_driver_sql(ddl)
        await conn.execute(
            insert(person),
            [
                {"id": 1, "name": "Ana", "note": "a:b", "embedding": [1.0, 0.0]},
                {"id": 2, "name": "Bo", "note": " :c", "embedding": [0.0, 1.0]},
            ],
        )
        await conn.execute(
            insert(account),
            [
                {"id": 10, "nick": "ana-main", "blocked": False},
                {"id": 11, "nick": "ana-save", "blocked": True},
                {"id": 20, "nick": "bo-main", "blocked": False},
            ],
        )
        await conn.execute(
            insert(owns),
            [{"id": 1, "account_id": 10}, {"id": 1, "account_id": 11}, {"id": 2, "account_id": 20}],
        )
        await conn.execute(insert(transfer), [{"id": 10, "to_id": 20}])
    await engine.dispose()
    return path


@pytest_asyncio.fixture(params=["native", "threaded"])
async def engine(request: pytest.FixtureRequest, database_path):
    engine = create_async_engine(f"spanner+aiospanner:///{database_path}?backend={request.param}")
    yield engine
    await engine.dispose()


async def test_gql_runs_with_labels_and_a_parameter(engine: AsyncEngine) -> None:
    statement = gql(
        "GRAPH FinGraph MATCH (:Person {id: @id})-[:Owns]->(a:Account) RETURN a.id AS id", id=1
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(statement)).all()
    assert sorted(rows) == [(10,), (11,)]


async def test_gql_runs_with_a_colon_that_touches_the_parameter(engine: AsyncEngine) -> None:
    statement = gql("GRAPH FinGraph MATCH (p:Person {id:@id}) RETURN p.name AS name", id=2)
    async with engine.connect() as conn:
        assert (await conn.execute(statement)).scalar_one() == "Bo"


async def test_gql_runs_with_colons_in_literals(engine: AsyncEngine) -> None:
    statement = gql(
        "GRAPH FinGraph MATCH (p:Person) WHERE p.note IN ('a:b', ' :c') /* :x */ "
        "RETURN p.id AS id -- :y\n"
    )
    async with engine.connect() as conn:
        assert sorted((await conn.execute(statement)).all()) == [(1,), (2,)]


async def test_gql_runs_with_a_hint_and_a_quoted_graph(engine: AsyncEngine) -> None:
    statement = gql(
        "@{USE_ADDITIONAL_PARALLELISM=TRUE} GRAPH `Group` MATCH (p:Person {id: @id}) RETURN p.name AS name",
        id=1,
    )
    async with engine.connect() as conn:
        assert (await conn.execute(statement)).scalar_one() == "Ana"


async def test_gql_returns_json_that_decodes(engine: AsyncEngine) -> None:
    statement = gql(
        "GRAPH FinGraph MATCH (p:Person {id: @id}) RETURN SAFE_TO_JSON(p) AS node", id=1
    ).columns(node=JSON)
    async with engine.connect() as conn:
        node = (await conn.execute(statement)).scalar_one()
    assert node["kind"] == "node"
    assert node["labels"] == ["Person"]
    assert node["properties"]["name"] == "Ana"


async def test_gql_runs_in_a_read_write_transaction(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        result = await conn.execute(gql("GRAPH FinGraph MATCH (a:Account) RETURN COUNT(*) AS n"))
        assert result.scalar_one() == 3


async def test_gql_runs_in_a_session(engine: AsyncEngine) -> None:
    async with AsyncSession(engine) as session:
        result = await session.execute(
            gql(
                "GRAPH FinGraph MATCH (a:Account) WHERE a.blocked = @blocked RETURN a.nick AS nick",
                blocked=True,
            )
        )
        assert result.scalars().all() == ["ana-save"]


async def test_gql_binds_a_typed_vector(engine: AsyncEngine) -> None:
    statement = gql(
        "GRAPH FinGraph MATCH (p:Person) "
        "RETURN p.id AS id, COSINE_DISTANCE(p.embedding, @query) AS distance"
    ).bindparams(bindparam("query", [1.0, 0.0], type_=Vector(2)))
    async with engine.connect() as conn:
        rows = sorted((await conn.execute(statement)).all())
    assert [(row[0], round(row[1], 3)) for row in rows] == [(1, 0.0), (2, 1.0)]


async def test_a_label_chosen_at_run_time_is_quoted(engine: AsyncEngine) -> None:
    label = quote_identifier("Account")
    statement = gql(f"GRAPH FinGraph MATCH (n:{label}) RETURN COUNT(*) AS n")
    async with engine.connect() as conn:
        assert (await conn.execute(statement)).scalar_one() == 3


async def test_graph_table_joins_with_a_table(engine: AsyncEngine) -> None:
    gt = graph_table(
        "FinGraph",
        "MATCH (p:Person {id: @pid})-[:Owns]->(a:Account) RETURN p.id AS person_id, a.id AS account_id",
        column("person_id", INT64),
        column("account_id", INT64),
    )
    statement = (
        select(person.c.name, account.c.nick)
        .join(gt, gt.c.person_id == person.c.id)
        .join(account, account.c.id == gt.c.account_id)
        .order_by(account.c.nick)
        .params(pid=1)
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(statement)).all()
    assert rows == [("Ana", "ana-main"), ("Ana", "ana-save")]


async def test_graph_table_filters_in_a_cte(engine: AsyncEngine) -> None:
    # The emulator rejects a WHERE on the columns of GRAPH_TABLE itself (ADR-0006);
    # a CTE around it works.
    gt = graph_table(
        "FinGraph",
        "MATCH (p:Person)-[:Owns]->(a:Account) RETURN p.name AS owner, a.nick AS nick",
        column("owner", STRING),
        column("nick", STRING),
        name="owned",
    )
    owned = select(gt.c.owner, gt.c.nick).cte("owned_cte")
    statement = select(owned).where(owned.c.nick.like("%main")).order_by(owned.c.owner)
    async with engine.connect() as conn:
        assert (await conn.execute(statement)).all() == [("Ana", "ana-main"), ("Bo", "bo-main")]


async def test_graph_table_takes_json_columns(engine: AsyncEngine) -> None:
    gt = graph_table(
        "FinGraph",
        "MATCH (p:Person {id: @pid}) RETURN SAFE_TO_JSON(p) AS node",
        column("node", JSON),
    )
    async with engine.connect() as conn:
        node = (await conn.execute(select(gt.c.node).params(pid=2))).scalar_one()
    assert node["properties"]["name"] == "Bo"


async def test_graph_table_quotes_a_reserved_graph_name(engine: AsyncEngine) -> None:
    gt = graph_table("Group", "MATCH (p:Person) RETURN p.id AS id", column("id", INT64))
    async with engine.connect() as conn:
        assert sorted((await conn.execute(select(gt.c.id))).all()) == [(1,), (2,)]


async def test_graph_table_binds_a_typed_vector_in_its_body(engine: AsyncEngine) -> None:
    body = gql(
        "MATCH (p:Person) RETURN p.id AS id, COSINE_DISTANCE(p.embedding, @query) AS distance"
    ).bindparams(bindparam("query", type_=Vector(2)))
    gt = graph_table("FinGraph", body, column("id", INT64), column("distance", FLOAT32))
    close = select(gt.c.id, gt.c.distance).cte("close")
    statement = select(close.c.id).where(close.c.distance < 0.5).params(query=[1.0, 0.0])
    async with engine.connect() as conn:
        assert (await conn.execute(statement)).all() == [(1,)]


async def test_raw_text_with_labels_is_what_gql_fixes(engine: AsyncEngine) -> None:
    statement = text("GRAPH FinGraph MATCH (:Person)-[:Owns]->(a) RETURN a.id AS id")
    async with engine.connect() as conn:
        with pytest.raises(Exception, match="bind parameter"):
            await conn.execute(statement)
