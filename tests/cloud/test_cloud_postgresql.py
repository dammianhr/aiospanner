"""PostgreSQL-dialect databases on real Spanner: what the emulator cannot show.

The emulator does not enforce the rules of an approximate search on ``USING scann``
indexes (before 1.5.60 it rejected them and ``spanner.approx_*``) and was used
to decide several dialect rules (``random()``, ``char_length()``, ``LIMIT ALL``);
the order of ``RETURNING`` rows and the reflected type names were never observed.
These tests check each of them on a real Enterprise instance. The emulator
integration tests of ``tests/integration/test_pg_*.py`` cover the rest of the dialect.
"""

import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import (
    BigInteger,
    Column,
    Index,
    String,
    Table,
    Uuid,
    exc,
    func,
    insert,
    inspect,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from aiospanner import (
    Database,
    DatabasePath,
    IntegrityError,
    NotSupportedError,
    ProgrammingError,
)
from aiospanner.sqlalchemy import (
    FLOAT32,
    Vector,
    approx_cosine_distance,
    cosine_distance,
    force_index,
    run_transaction,
)

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]
DIMENSIONS = 8
ROWS = 300
NUM_LEAVES = 4
TOP_K = 10
MIN_RECALL = 0.8
SEED = 20261209

Factory = Callable[..., Awaitable[DatabasePath]]
Opener = Callable[..., AbstractAsyncContextManager[Database]]


class Base(DeclarativeBase):
    pass


class Widget(Base):
    __tablename__ = "widgets"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # identity column
    name: Mapped[str] = mapped_column(String(40))


items = Table(
    "items",
    Base.metadata,
    Column("id", BigInteger, primary_key=True),
    Column("name", String(40), nullable=False),
    Column("ratio", FLOAT32),
)
tagged = Table(
    "tagged",
    Base.metadata,
    Column("id", Uuid, primary_key=True, default=uuid.uuid4),
    Column("name", String(40), nullable=False),
)
nullable_docs = Table(
    "nullable_docs",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("embedding", Vector(DIMENSIONS)),
)
notnull_docs = Table(
    "notnull_docs",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("embedding", Vector(DIMENSIONS), nullable=False),
)


def _vector_index(table: Table) -> Index:
    """An index declared outside the table, so ``create_all`` does not build it before the load."""
    return Index(
        f"{table.name}_ix",
        table.c.embedding,
        spanner_vector=True,
        spanner_distance_type="COSINE",
        spanner_tree_depth=2,
        spanner_num_leaves=NUM_LEAVES,
        _table=table,
    )


def _vectors() -> list[tuple[int, list[float]]]:
    rng = random.Random(SEED)
    return [(i, [rng.gauss(0, 1) for _ in range(DIMENSIONS)]) for i in range(ROWS)]


def _url(path: DatabasePath, backend: str) -> str:
    return f"spanner+aiospanner:///{path}?backend={backend}&dialect=postgresql"


@pytest_asyncio.fixture(scope="module")
async def pg_path(cloud_database_factory: Factory) -> DatabasePath:
    """A PostgreSQL-dialect database whose tables come from the dialect's own DDL."""
    path = await cloud_database_factory((), dialect="postgresql")
    engine = create_async_engine(_url(path, "native"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()
    return path


@pytest_asyncio.fixture(scope="module")
async def vector_ready(pg_path: DatabasePath, open_cloud_database: Opener) -> list[Index]:
    """Load both vector tables, then build their indexes: Spanner trains an index on the rows."""
    indexes = [_vector_index(nullable_docs), _vector_index(notnull_docs)]
    async with open_cloud_database(pg_path, "native", dialect="postgresql") as db:
        await db.insert("nullable_docs", ["id", "embedding"], _vectors())
        await db.insert("notnull_docs", ["id", "embedding"], _vectors())
    engine = create_async_engine(_url(pg_path, "native"))
    try:
        async with engine.begin() as conn:
            for index in indexes:
                await conn.run_sync(index.create)
    finally:
        await engine.dispose()
    return indexes


@pytest_asyncio.fixture(scope="module", params=BACKENDS)
async def engine(
    request: pytest.FixtureRequest, pg_path: DatabasePath
) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(_url(pg_path, request.param))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(scope="module", params=BACKENDS)
async def db(
    request: pytest.FixtureRequest, pg_path: DatabasePath, open_cloud_database: Opener
) -> AsyncIterator[Database]:
    async with open_cloud_database(pg_path, request.param, dialect="postgresql") as database:
        yield database


def _backend(engine: AsyncEngine) -> str:
    return str(engine.url.query["backend"])


def _key() -> int:
    """A primary key that no other test of the module uses."""
    return 10**9 + uuid.uuid4().int % 10**9


async def test_a_database_with_the_wrong_dialect_is_reported(
    pg_path: DatabasePath, engine: AsyncEngine
) -> None:
    async with engine.connect() as conn:
        assert await conn.scalar(select(func.length("abc"))) == 3
    wrong = create_async_engine(f"spanner+aiospanner:///{pg_path}?backend={_backend(engine)}")
    try:
        with pytest.raises(exc.ArgumentError, match=r"dialect=postgresql"):
            async with wrong.connect():
                pass
    finally:
        await wrong.dispose()


async def test_returning_order_matches_values_order_across_batches(engine: AsyncEngine) -> None:
    """``sort_by_parameter_order`` relies on RETURNING following VALUES; check it on the service.

    Client-side UUID keys let SQLAlchemy send many rows per statement; identity keys
    are inserted one statement per row, where the order is trivially right.
    """
    tag = f"{_backend(engine)}-"
    rows = [{"name": f"{tag}{i:05d}"} for i in range(900)]
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(tagged).returning(tagged.c.id, tagged.c.name, sort_by_parameter_order=True),
            rows,
        )
        returned = result.all()
        assert [name for _, name in returned] == [row["name"] for row in rows]
        stored = dict(
            (
                await conn.execute(
                    select(tagged.c.id, tagged.c.name).where(tagged.c.name.like(f"{tag}%"))
                )
            ).all()
        )
    assert all(stored[id_] == name for id_, name in returned)  # each id belongs to its own row


async def test_orm_bulk_identity_keys_belong_to_their_objects(engine: AsyncEngine) -> None:
    """Identity keys read back from a flush belong to the object that got them.

    Spanner may abort any read-write transaction, so the unit of work runs in
    ``run_transaction`` as the docs advise; a plain ``engine.begin()`` does not retry.
    """
    tag = f"{_backend(engine)}-orm-"

    def work(sync_conn: Any) -> None:
        with Session(sync_conn) as session:
            objects = [Widget(name=f"{tag}{i:03d}") for i in range(60)]
            session.add_all(objects)
            session.flush()
            assigned = {w.id: w.name for w in objects}
            stored = dict(
                session.execute(
                    select(Widget.id, Widget.name).where(Widget.name.like(f"{tag}%"))
                ).all()
            )
            assert assigned == stored

    async def unit(conn: AsyncConnection) -> None:
        await conn.run_sync(work)

    await run_transaction(engine, unit)


async def test_real_column_round_trips(engine: AsyncEngine) -> None:
    """``REAL`` creates a float4 column: a float8 parameter must still be accepted."""
    name = f"real-{_backend(engine)}"
    async with engine.begin() as conn:
        await conn.execute(insert(items), [{"name": name, "ratio": 1.5}])
        stored = await conn.scalar(select(items.c.ratio).where(items.c.name == name))
    assert stored == 1.5


@pytest.mark.parametrize(
    "sql", ["SELECT random() < 2", "SELECT char_length('abcd')", "SELECT 1 LIMIT ALL"]
)
async def test_statements_rejected_by_the_emulator_are_rejected_by_the_service(
    db: Database, sql: str
) -> None:
    """The dialect forbids or rewrites these because the emulator failed them; so does the service."""
    with pytest.raises(NotSupportedError):
        await db.execute(sql)


async def test_pg_errors_are_translated(db: Database) -> None:
    key = _key()
    await db.insert("widgets", ["id", "name"], [(key, "dup")])
    with pytest.raises(IntegrityError):
        await db.insert("widgets", ["id", "name"], [(key, "dup")])
    with pytest.raises(ProgrammingError):
        await db.execute("SELECT * FROM no_such_table")


async def test_googlesql_syntax_is_a_programming_error_on_a_pg_database(db: Database) -> None:
    with pytest.raises(ProgrammingError):
        await db.execute("SELECT id FROM widgets WHERE id = @id", {"id": 1})


async def test_data_api_on_a_pg_database(db: Database) -> None:
    key = _key()
    await db.insert_or_update("widgets", ["id", "name"], [(key, "a"), (key + 1, "b")])
    changed = await db.execute_partitioned_dml(
        "UPDATE widgets SET name = $1 WHERE id >= $2 AND id <= $3",
        {"p1": "pdml", "p2": key, "p3": key + 1},
    )
    assert changed >= 2
    names = await db.execute("SELECT name FROM widgets WHERE id = ANY($1)", {"p1": [key, key + 1]})
    assert names.rows == [("pdml",), ("pdml",)]


async def test_vector_indexes_are_ready_and_reflected(
    engine: AsyncEngine, vector_ready: list[Index]
) -> None:
    # INFORMATION_SCHEMA queries cannot run in a read-write transaction: use single-use reads.
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        states = (
            await conn.execute(
                text(
                    "SELECT index_name, index_type, index_state FROM information_schema.indexes "
                    "WHERE table_name IN ('nullable_docs', 'notnull_docs') "
                    "AND index_type <> 'PRIMARY_KEY' ORDER BY index_name"
                )
            )
        ).all()
        reflected = await conn.run_sync(
            lambda sync_conn: sync_conn.dialect.get_vector_indexes(sync_conn, "nullable_docs")
        )
        column = await conn.run_sync(
            lambda sync_conn: {
                c["name"]: c for c in inspect(sync_conn).get_columns("notnull_docs")
            }["embedding"]
        )
    assert states == [
        ("notnull_docs_ix", "ScaNN", "READ_WRITE"),
        ("nullable_docs_ix", "ScaNN", "READ_WRITE"),
    ]
    assert [index["name"] for index in reflected] == ["nullable_docs_ix"]
    assert isinstance(column["type"], Vector)
    assert column["type"].dimensions == DIMENSIONS
    assert column["nullable"] is False


async def test_ann_matches_exact_search_with_good_recall(
    engine: AsyncEngine, vector_ready: list[Index]
) -> None:
    rng = random.Random(SEED + 1)
    vectors = _vectors()
    queries = [vectors[i][1] for i in rng.sample(range(ROWS), 6)]
    recalls = []
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        for table in (nullable_docs, notnull_docs):
            for values in queries:
                ann = (
                    select(table.c.id)
                    .order_by(
                        approx_cosine_distance(
                            table.c.embedding, values, num_leaves_to_search=NUM_LEAVES
                        )
                    )
                    .limit(TOP_K)
                )
                exact = (
                    select(table.c.id)
                    .order_by(cosine_distance(table.c.embedding, values), table.c.id)
                    .limit(TOP_K)
                )
                if table is nullable_docs:  # its index leaves NULL vectors out
                    ann = ann.where(table.c.embedding.is_not(None))
                    exact = exact.where(table.c.embedding.is_not(None))
                approx_ids = (await conn.scalars(force_index(ann, table, f"{table.name}_ix"))).all()
                exact_ids = (await conn.scalars(exact)).all()
                assert len(approx_ids) == len(exact_ids) == TOP_K
                recalls.append(len(set(approx_ids) & set(exact_ids)) / TOP_K)
    assert sum(recalls) / len(recalls) >= MIN_RECALL, recalls


async def test_ann_on_a_null_filtered_index_needs_the_not_null_filter(
    engine: AsyncEngine, vector_ready: list[Index]
) -> None:
    """Documented behavior: without ``IS NOT NULL`` the null-filtered index cannot serve the query."""
    ann = force_index(
        select(nullable_docs.c.id)
        .order_by(
            approx_cosine_distance(
                nullable_docs.c.embedding, [0.1] * DIMENSIONS, num_leaves_to_search=NUM_LEAVES
            )
        )
        .limit(3),
        nullable_docs,
        "nullable_docs_ix",
    )
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        with pytest.raises(exc.ProgrammingError, match="filters nulls"):
            await conn.execute(ann)
