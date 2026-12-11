"""Vector search on a real Enterprise instance: a vector index, ANN recall and query rules."""

import random
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio
from google.api_core import exceptions as gexc
from google.cloud.spanner_v1 import param_types
from sqlalchemy import BigInteger, Column, Index, MetaData, Table, insert, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner import Database, DatabasePath, ProgrammingError
from aiospanner.sqlalchemy import Vector, approx_cosine_distance, cosine_distance, force_index

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]
DIMENSIONS = 12
CLUSTERS = 20
ROWS = 400
NUM_LEAVES = 20
LEAVES_TO_SEARCH = 10
TOP_K = 10
MIN_RECALL = 0.8
SEED = 20261118
INDEX = "docs_by_embedding"

Opener = Callable[..., AbstractAsyncContextManager[Database]]
Factory = Callable[[Sequence[str]], Awaitable[DatabasePath]]

SCHEMA = [
    f"""CREATE TABLE docs (
        id INT64 NOT NULL,
        cluster INT64 NOT NULL,
        embedding ARRAY<FLOAT32>(vector_length=>{DIMENSIONS}) NOT NULL,
    ) PRIMARY KEY (id)""",
]
VECTOR_INDEX = (
    f"CREATE VECTOR INDEX {INDEX} ON docs(embedding) "
    f"OPTIONS (distance_type = 'COSINE', tree_depth = 2, num_leaves = {NUM_LEAVES})"
)
APPROX = (
    "APPROX_COSINE_DISTANCE(embedding, @q, "
    f"""options => JSON '{{"num_leaves_to_search": {LEAVES_TO_SEARCH}}}')"""
)
KNN = f"SELECT id FROM docs ORDER BY COSINE_DISTANCE(embedding, @q), id LIMIT {TOP_K}"
ANN = f"SELECT id FROM docs@{{FORCE_INDEX={INDEX}}} ORDER BY {APPROX} LIMIT {TOP_K}"
REJECTED_SHAPES = {
    "wrapped": f"SELECT id FROM docs@{{FORCE_INDEX={INDEX}}} ORDER BY 1 - {APPROX} LIMIT {TOP_K}",
    "no-limit": f"SELECT id FROM docs@{{FORCE_INDEX={INDEX}}} ORDER BY {APPROX}",
    "second-key": f"SELECT id FROM docs@{{FORCE_INDEX={INDEX}}} ORDER BY {APPROX}, id LIMIT {TOP_K}",
}
VECTOR_INDEX_STATES = text(
    "SELECT INDEX_NAME, INDEX_TYPE, INDEX_STATE FROM INFORMATION_SCHEMA.INDEXES "
    "WHERE TABLE_SCHEMA = '' AND TABLE_NAME = :table_name AND INDEX_TYPE = 'VECTOR'"
)
"""The readiness query of ``test_vector_index_is_ready``, for any table, through SQLAlchemy."""

docs = Table(
    "docs",
    MetaData(),
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("cluster", BigInteger, nullable=False),
    Column("embedding", Vector(DIMENSIONS), nullable=False),
)
"""The ``docs`` table of ``SCHEMA``, for SQLAlchemy statements; never created from here."""

SCRATCH_ROWS = 20
"""Rows of the table the metadata test creates: one per cluster."""
SCRATCH_LEAVES = 2
"""``num_leaves`` of its vector index; ANN queries search every leaf."""


def _dataset() -> tuple[list[tuple[int, int, list[float]]], list[list[float]]]:
    """Deterministic clustered vectors and one query near each of the first clusters."""
    rng = random.Random(SEED)
    centers = [[rng.gauss(0, 1) for _ in range(DIMENSIONS)] for _ in range(CLUSTERS)]
    rows = [
        (i, i % CLUSTERS, [value + rng.gauss(0, 0.1) for value in centers[i % CLUSTERS]])
        for i in range(ROWS)
    ]
    queries = [[value + rng.gauss(0, 0.05) for value in center] for center in centers[:8]]
    return rows, queries


ROWS_DATA, QUERIES = _dataset()


@pytest_asyncio.fixture(scope="module")
async def vector_path(cloud_database_factory: Factory, open_cloud_database: Opener) -> DatabasePath:
    path = await cloud_database_factory(SCHEMA)
    async with open_cloud_database(path, "native") as db:
        written = await db.insert("docs", ["id", "cluster", "embedding"], ROWS_DATA)
        assert written.rows == ROWS
        await db.update_ddl([VECTOR_INDEX])  # built after the load, so it trains on the data
    return path


@pytest.fixture(scope="module", params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    """The backend of ``db`` and ``engine``, so a test using both compares one backend."""
    return str(request.param)


@pytest_asyncio.fixture(scope="module")
async def db(
    backend: str, vector_path: DatabasePath, open_cloud_database: Opener
) -> AsyncIterator[Database]:
    async with open_cloud_database(vector_path, backend) as database:
        yield database


@pytest_asyncio.fixture(scope="module")
async def engine(backend: str, vector_path: DatabasePath) -> AsyncIterator[AsyncEngine]:
    """A SQLAlchemy engine on the module's database.

    The URL carries no emulator host: the ``cloud_instance`` fixture removed
    ``SPANNER_EMULATOR_HOST`` for the session, as ``test_cloud_sqlalchemy`` relies on.
    """
    engine = create_async_engine(f"spanner+aiospanner:///{vector_path}?backend={backend}")
    yield engine
    await engine.dispose()


FLOAT32_VECTOR = {"q": param_types.Array(param_types.FLOAT32)}


def _query_args(values: list[float]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The ``@q`` parameter and its explicit types for ``Database.execute``.

    With the numpy extra the float32 type is inferred from the array, which is the
    path users take. Without it a plain list would be inferred as ``ARRAY<FLOAT64>``,
    so the type is passed explicitly.
    """
    try:
        import numpy as np
    except ImportError:
        return {"q": values}, FLOAT32_VECTOR
    return {"q": np.asarray(values, dtype=np.float32)}, None


async def test_vector_index_is_ready(db: Database) -> None:
    rows = await db.execute(
        "SELECT INDEX_NAME, INDEX_TYPE, INDEX_STATE FROM INFORMATION_SCHEMA.INDEXES "
        "WHERE TABLE_SCHEMA = '' AND TABLE_NAME = 'docs' AND INDEX_TYPE = 'VECTOR'"
    )
    assert rows.rows == [(INDEX, "VECTOR", "READ_WRITE")]


async def test_ann_recall_against_exact_knn(db: Database) -> None:
    recalls = []
    for values in QUERIES:
        query, types = _query_args(values)
        exact = await db.execute(KNN, query, param_types=types)
        approx = await db.execute(ANN, query, param_types=types)
        assert len(exact.rows) == len(approx.rows) == TOP_K
        recalls.append(len(set(exact.scalars()) & set(approx.scalars())) / TOP_K)
    assert sum(recalls) / len(recalls) >= MIN_RECALL, recalls

    explicit = await db.execute(ANN, {"q": QUERIES[0]}, param_types=FLOAT32_VECTOR)
    query, types = _query_args(QUERIES[0])
    inferred = await db.execute(ANN, query, param_types=types)
    # Two ANN searches that search fewer leaves than the index has: compare the
    # neighbors found, not their approximate order.
    assert sorted(explicit.scalars()) == sorted(inferred.scalars())
    exact = await db.execute(KNN, {"q": QUERIES[0]}, param_types=FLOAT32_VECTOR)
    clusters = await db.execute(
        "SELECT DISTINCT cluster FROM docs WHERE id IN UNNEST(@ids)", {"ids": exact.scalars()}
    )
    assert clusters.scalars() == [0]  # the query sits next to the center of cluster 0


@pytest.mark.parametrize("shape", list(REJECTED_SHAPES))
async def test_invalid_ann_shapes_are_rejected(db: Database, shape: str) -> None:
    with pytest.raises(ProgrammingError) as info:
        query, types = _query_args(QUERIES[0])
        await db.execute(REJECTED_SHAPES[shape], query, param_types=types)
    assert isinstance(info.value.__cause__, gexc.InvalidArgument)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_vector_index_reflection(backend: str, vector_path: DatabasePath) -> None:
    engine = create_async_engine(f"spanner+aiospanner:///{vector_path}?backend={backend}")
    try:
        async with engine.connect() as conn:
            indexes = await conn.run_sync(
                lambda sync_conn: sync_conn.dialect.get_vector_indexes(sync_conn, "docs")
            )
            regular = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_indexes("docs"))
    finally:
        await engine.dispose()
    assert indexes == [{"name": INDEX, "column_names": ["embedding"], "storing": []}]
    assert regular == []


async def test_sqlalchemy_ann_matches_raw_sql_and_keeps_recall(
    db: Database, engine: AsyncEngine
) -> None:
    recalls = []
    # Reads only: single-use reads cannot be aborted by a schema change that the module's other
    # tests make on the shared database, as a read-write transaction can ("Database schema
    # probably changed during transaction"), and they are how the raw queries below run.
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        for values in QUERIES:
            ann = force_index(
                select(docs.c.id)
                .order_by(
                    approx_cosine_distance(
                        docs.c.embedding, values, num_leaves_to_search=LEAVES_TO_SEARCH
                    )
                )
                .limit(TOP_K),
                docs,
                INDEX,
            )
            knn = (
                select(docs.c.id)
                .order_by(cosine_distance(docs.c.embedding, values), docs.c.id)
                .limit(TOP_K)
            )
            approx = (await conn.scalars(ann)).all()
            exact = (await conn.scalars(knn)).all()

            query, types = _query_args(values)
            raw_approx = await db.execute(ANN, query, param_types=types)
            raw_exact = await db.execute(KNN, query, param_types=types)
            assert sorted(approx) == sorted(raw_approx.scalars())  # ANN: same neighbors
            assert list(exact) == raw_exact.scalars()
            assert len(approx) == len(exact) == TOP_K
            recalls.append(len(set(exact) & set(approx)) / TOP_K)
    assert sum(recalls) / len(recalls) >= MIN_RECALL, recalls


async def test_vector_index_from_metadata_is_ready_and_dropped(
    engine: AsyncEngine, backend: str
) -> None:
    metadata = MetaData()
    table = Table(
        f"scratch_docs_{backend}",  # one table per backend: both share the module's database
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("embedding", Vector(DIMENSIONS), nullable=False),
    )
    index_name = f"scratch_docs_{backend}_by_embedding"

    def build_index() -> Index:
        """The vector index, attached to the table only after the rows are loaded.

        Spanner trains the index tree when it creates the index, so it is created
        after the load; attached earlier, ``create_all`` would create it on an
        empty table.
        """
        return Index(
            index_name,
            table.c.embedding,
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_tree_depth=2,
            spanner_num_leaves=SCRATCH_LEAVES,
        )

    rows = [{"id": id_, "embedding": values} for id_, _, values in ROWS_DATA[:SCRATCH_ROWS]]
    target = rows[3]
    ann = force_index(
        select(table.c.id)
        .order_by(
            approx_cosine_distance(
                table.c.embedding, target["embedding"], num_leaves_to_search=SCRATCH_LEAVES
            )
        )
        .limit(1),
        table,
        index_name,
    )

    def index_exists(sync_conn: Any) -> bool:
        return bool(sync_conn.dialect.has_index(sync_conn, table.name, index_name))

    index: Index | None = None
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)  # CREATE TABLE only: no index yet
        async with engine.begin() as conn:
            await conn.execute(insert(table), rows)
        index = build_index()
        async with engine.begin() as conn:
            await conn.run_sync(index.create)  # CREATE VECTOR INDEX, trained on the rows
        # INFORMATION_SCHEMA queries cannot run in a read-write transaction: use single-use reads.
        async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
            states = (await conn.execute(VECTOR_INDEX_STATES, {"table_name": table.name})).all()
            nearest = await conn.scalar(ann)  # every leaf searched: the stored vector itself
        assert [tuple(row) for row in states] == [(index_name, "VECTOR", "READ_WRITE")]
        assert nearest == target["id"]

        async with engine.begin() as conn:
            await conn.run_sync(index.drop)
        async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
            states = (await conn.execute(VECTOR_INDEX_STATES, {"table_name": table.name})).all()
            exists = await conn.run_sync(index_exists)
        assert states == []
        assert not exists
    finally:
        async with engine.begin() as conn:  # Spanner drops a table only once its indexes are gone
            if index is not None:
                await conn.run_sync(index.drop, checkfirst=True)
            await conn.run_sync(table.drop, checkfirst=True)


async def test_pct_leaves_to_search_finds_the_stored_vector(
    engine: AsyncEngine, backend: str
) -> None:
    """``pct_leaves_to_search=100.0`` searches every leaf of an index created after the load.

    The emulator rejects ``pct_leaves_to_search``, so only a real instance checks it.
    """
    table = Table(
        f"pct_docs_{backend}",  # one table per backend: both share the module's database
        MetaData(),
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("embedding", Vector(DIMENSIONS), nullable=False),
    )
    index_name = f"pct_docs_{backend}_by_embedding"
    rows = [{"id": id_, "embedding": values} for id_, _, values in ROWS_DATA[:SCRATCH_ROWS]]
    target = rows[5]
    ann = force_index(
        select(table.c.id)
        .order_by(
            approx_cosine_distance(
                table.c.embedding, target["embedding"], pct_leaves_to_search=100.0
            )
        )
        .limit(1),
        table,
        index_name,
    )
    index: Index | None = None
    try:
        async with engine.begin() as conn:
            await conn.run_sync(table.create)
        async with engine.begin() as conn:
            await conn.execute(insert(table), rows)
        index = Index(  # built after the load, so the index trains on the rows
            index_name,
            table.c.embedding,
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_tree_depth=2,
            spanner_num_leaves=SCRATCH_LEAVES,
        )
        async with engine.begin() as conn:
            await conn.run_sync(index.create)
        async with engine.connect() as conn:
            assert await conn.scalar(ann) == target["id"]
    finally:
        async with engine.begin() as conn:  # Spanner drops a table only once its indexes are gone
            if index is not None:
                await conn.run_sync(index.drop, checkfirst=True)
            await conn.run_sync(table.drop, checkfirst=True)
