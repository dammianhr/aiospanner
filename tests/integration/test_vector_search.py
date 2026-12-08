import decimal
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import (
    BigInteger,
    Column,
    Float,
    Index,
    MetaData,
    String,
    Table,
    event,
    exc,
    insert,
    inspect,
    select,
)
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import (
    ARRAY,
    FLOAT32,
    Vector,
    approx_cosine_distance,
    approx_euclidean_distance,
    cosine_distance,
    dot_product,
    euclidean_distance,
    force_index,
)

pytestmark = pytest.mark.integration

INDEX = "docs_by_embedding"


class Base(DeclarativeBase):
    pass


class Doc(Base):
    __tablename__ = "vector_docs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    title: Mapped[str] = mapped_column(String(20))
    embedding: Mapped[list[float] | None] = mapped_column(Vector(3))

    __table_args__ = (
        Index(
            INDEX,
            "embedding",
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_tree_depth=2,
            spanner_num_leaves=10,
            spanner_storing=["title"],
        ),
    )


docs = Doc.__table__

arrays = Table(
    "vector_arrays",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("doubles", ARRAY(Float)),
    Column("singles", ARRAY(FLOAT32)),
)
"""Float arrays without a vector length: exact functions accept them too."""

KEYED_INDEX = "keyed_by_embedding"
keyed = Table(
    "vector_keyed",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("category", String(10)),
    Column("title", String(20)),
    Column("embedding", Vector(3)),
    Index(
        KEYED_INDEX,
        "embedding",
        "category",
        spanner_vector=True,
        spanner_distance_type="EUCLIDEAN",
        spanner_tree_depth=3,
        spanner_num_leaves=4,
        spanner_num_branches=2,
        spanner_storing=["title"],
        spanner_null_filtered_columns=["category", "title"],
    ),
)
"""A vector index with an extra key column and more NULL-filtered columns."""
KEYED_ROWS = [
    {"id": 1, "category": "a", "title": "x", "embedding": [1.0, 0.0, 0.0]},
    {"id": 2, "category": "b", "title": "x too", "embedding": [0.95, 0.05, 0.0]},
    {"id": 3, "category": "a", "title": "y", "embedding": [0.0, 1.0, 0.0]},
    {"id": 4, "category": None, "title": "no category", "embedding": [1.0, 0.0, 0.0]},
]

# A table of its own for the test that drops its index, so the other tests can
# share one database: the emulator caps an instance at 100 databases.
scratch_metadata = MetaData()
scratch = Table(
    "vector_scratch",
    scratch_metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("embedding", Vector(3), nullable=False),
)
scratch_index = Index(
    "scratch_by_embedding",
    scratch.c.embedding,
    spanner_vector=True,
    spanner_distance_type="EUCLIDEAN",
    spanner_tree_depth=3,
    spanner_num_leaves=10,
    spanner_num_branches=2,
)

ROWS = [
    {"id": 1, "title": "x", "embedding": [1.0, 0.0, 0.0]},
    {"id": 2, "title": "y", "embedding": [0.0, 1.0, 0.0]},
    {"id": 3, "title": "z", "embedding": [0.0, 0.0, 1.0]},
    {"id": 4, "title": "mostly x", "embedding": [0.9, 0.1, 0.0]},
    {"id": 5, "title": "none", "embedding": None},
]
QUERY = [1.0, 0.05, 0.0]


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def database_path(spanner_database_factory):
    """One database for the module, with the schema and rows created by create_all()."""
    path = await spanner_database_factory()
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(insert(docs), ROWS)
        await conn.execute(insert(keyed), KEYED_ROWS)
        for id_, values in ((1, [1.0, 0.0, 0.0]), (2, [0.0, 3.0, 0.0])):
            await conn.execute(insert(arrays).values(id=id_, doubles=values, singles=values))
    await engine.dispose()
    return path


@pytest_asyncio.fixture(params=["native", "threaded"])
async def engine(request: pytest.FixtureRequest, database_path) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(f"spanner+aiospanner:///{database_path}?backend={request.param}")
    yield engine
    await engine.dispose()


async def test_create_all_creates_the_vector_index(engine: AsyncEngine) -> None:
    def reflect(sync_conn) -> tuple[list, list, bool]:
        return (
            sync_conn.dialect.get_vector_indexes(sync_conn, "vector_docs"),
            inspect(sync_conn).get_indexes("vector_docs"),
            sync_conn.dialect.has_index(sync_conn, "vector_docs", INDEX),
        )

    async with engine.connect() as conn:
        vector, regular, exists = await conn.run_sync(reflect)

    assert vector == [{"name": INDEX, "column_names": ["embedding"], "storing": ["title"]}]
    assert regular == []  # vector indexes stay out of get_indexes()
    assert exists


async def test_index_create_checkfirst_and_drop(engine: AsyncEngine) -> None:
    def vector_indexes(sync_conn) -> tuple[list, bool]:
        dialect = sync_conn.dialect
        return (
            dialect.get_vector_indexes(sync_conn, "vector_scratch"),
            dialect.has_index(sync_conn, "vector_scratch", "scratch_by_embedding"),
        )

    try:
        async with engine.begin() as conn:
            await conn.run_sync(scratch_metadata.create_all)
        async with engine.connect() as conn:
            assert await conn.run_sync(vector_indexes) == (
                [{"name": "scratch_by_embedding", "column_names": ["embedding"], "storing": []}],
                True,
            )

        async with engine.begin() as conn:
            await conn.run_sync(scratch_index.create, checkfirst=True)  # exists: nothing to do
        # DDL is applied at commit, so a duplicate fails when the block exits.
        with pytest.raises(exc.ProgrammingError, match="Duplicate name"):
            async with engine.begin() as conn:
                await conn.run_sync(scratch_index.create)

        async with engine.begin() as conn:
            await conn.run_sync(scratch_index.drop)
        async with engine.connect() as conn:
            assert await conn.run_sync(vector_indexes) == ([], False)
    finally:
        # The other backend reuses the table name: leave the database as it was.
        async with engine.begin() as conn:
            await conn.run_sync(scratch_index.drop, checkfirst=True)
        async with engine.begin() as conn:
            await conn.run_sync(scratch.drop, checkfirst=True)


async def test_knn_with_the_orm(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    distance = cosine_distance(Doc.embedding, QUERY)
    async with sessions() as session:
        nearest = await session.scalars(
            select(Doc).where(Doc.embedding.is_not(None)).order_by(distance).limit(2)
        )
        assert [doc.title for doc in nearest] == ["x", "mostly x"]


async def test_exact_functions_compute_distances(engine: AsyncEngine) -> None:
    statement = select(
        cosine_distance(docs.c.embedding, [0.0, 1.0, 0.0]),
        euclidean_distance([0.0, 1.0, 0.0], docs.c.embedding),
        dot_product(docs.c.embedding, [2.0, 3.0, 0.0]),
    ).where(docs.c.id == 1)
    async with engine.connect() as conn:
        cosine, euclidean, dot = (await conn.execute(statement)).one()

    assert cosine == pytest.approx(1.0)
    assert euclidean == pytest.approx(2**0.5)
    assert dot == pytest.approx(2.0)


async def test_knn_with_numpy_query(engine: AsyncEngine) -> None:
    numpy = pytest.importorskip("numpy")
    statement = (
        select(docs.c.id)
        .where(docs.c.embedding.is_not(None))
        .order_by(dot_product(docs.c.embedding, numpy.array([0.0, 0.0, 1.0])).desc())
        .limit(1)
    )
    async with engine.connect() as conn:
        assert (await conn.scalars(statement)).all() == [3]


async def test_ann_with_force_index(engine: AsyncEngine) -> None:
    distance = approx_cosine_distance(docs.c.embedding, QUERY, num_leaves_to_search=10)
    statement = force_index(
        select(docs.c.id, docs.c.title, distance.label("distance"))
        .where(docs.c.embedding.is_not(None))
        .order_by(distance.label("distance"))
        .limit(2),
        docs,
        INDEX,
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(statement)).all()

    assert [(row.id, row.title) for row in rows] == [(1, "x"), (4, "mostly x")]
    assert rows[0].distance <= rows[1].distance


async def test_wrapped_approx_distance_is_rejected(engine: AsyncEngine) -> None:
    distance = approx_cosine_distance(docs.c.embedding, QUERY, num_leaves_to_search=10)
    statement = force_index(
        select(docs.c.id).where(docs.c.embedding.is_not(None)).order_by(1 - distance).limit(2),
        docs,
        INDEX,
    )
    async with engine.connect() as conn:
        with pytest.raises(exc.ProgrammingError, match="APPROX_COSINE_DISTANCE"):
            await conn.execute(statement)


async def test_each_num_leaves_to_search_reaches_spanner(engine: AsyncEngine) -> None:
    def ann(leaves: int):
        return force_index(
            select(docs.c.id)
            .where(docs.c.embedding.is_not(None))
            .order_by(approx_cosine_distance(docs.c.embedding, QUERY, num_leaves_to_search=leaves))
            .limit(1),
            docs,
            INDEX,
        )

    sent: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        sent.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        async with engine.connect() as conn:
            for leaves in (10, 20, 10):  # at least num_leaves: exact on real Spanner too
                assert (await conn.scalars(ann(leaves))).all() == [1]
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    options = [statement.split("options => ")[1].split(")")[0] for statement in sent]
    assert options == [
        """JSON '{"num_leaves_to_search": 10}'""",
        """JSON '{"num_leaves_to_search": 20}'""",
        """JSON '{"num_leaves_to_search": 10}'""",
    ]


async def test_vector_index_with_key_columns_and_null_filters(engine: AsyncEngine) -> None:
    def reflect(sync_conn) -> list:
        return sync_conn.dialect.get_vector_indexes(sync_conn, "vector_keyed")

    distance = approx_euclidean_distance(keyed.c.embedding, QUERY, num_leaves_to_search=4)
    statement = force_index(
        select(keyed.c.id)
        .where(
            keyed.c.embedding.is_not(None),
            keyed.c.category.is_not(None),
            keyed.c.title.is_not(None),
            keyed.c.category == "a",
        )
        .order_by(distance)
        .limit(2),
        keyed,
        KEYED_INDEX,
    )
    async with engine.connect() as conn:
        indexes = await conn.run_sync(reflect)
        nearest = (await conn.scalars(statement)).all()

    assert indexes == [
        {"name": KEYED_INDEX, "column_names": ["embedding", "category"], "storing": ["title"]}
    ]
    assert nearest == [1, 3]


@pytest.mark.parametrize(
    "query",
    [[0, 3, 0], [decimal.Decimal("0"), decimal.Decimal("3.0"), decimal.Decimal("0")]],
    ids=["ints", "decimals"],
)
async def test_float_arrays_accept_int_and_decimal_query_vectors(
    engine: AsyncEngine, query
) -> None:
    statement = select(
        arrays.c.id,
        euclidean_distance(arrays.c.doubles, query).label("doubles"),
        euclidean_distance(arrays.c.singles, query).label("singles"),
    ).order_by(arrays.c.id)
    async with engine.connect() as conn:
        rows = (await conn.execute(statement)).all()

    assert [(row.id, row.doubles, row.singles) for row in rows] == [
        (1, pytest.approx(10**0.5), pytest.approx(10**0.5)),
        (2, 0.0, 0.0),
    ]
