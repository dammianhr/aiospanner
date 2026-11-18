"""Vector search on a real Enterprise instance: a vector index, ANN recall and query rules."""

import random
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio
from google.api_core import exceptions as gexc
from google.cloud.spanner_v1 import param_types
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner import Database, DatabasePath, ProgrammingError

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


@pytest_asyncio.fixture(scope="module", params=BACKENDS)
async def db(
    request: pytest.FixtureRequest, vector_path: DatabasePath, open_cloud_database: Opener
) -> AsyncIterator[Database]:
    async with open_cloud_database(vector_path, request.param) as database:
        yield database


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
    assert explicit.scalars() == inferred.scalars()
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
