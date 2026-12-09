"""The PostgreSQL-dialect SQLAlchemy dialect against a PostgreSQL emulator database.

The emulator accepts vector indexes (``USING scann``) and the ``spanner.approx_*``
functions since version 1.5.60. It does not enforce the rules of an approximate
search and answers one with an exact search, so these tests show that the SQL
of the dialect runs, not that an index serves the query: recall and the query
rules are checked on real Spanner in ``tests/cloud/test_cloud_postgresql.py``.
"""

import datetime as dt
import decimal
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import (
    JSON,
    REAL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    MetaData,
    Numeric,
    Sequence,
    String,
    Table,
    Text,
    Uuid,
    delete,
    exc,
    func,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, selectinload

from aiospanner.sqlalchemy import ARRAY, FLOAT32, Vector, force_index, statement_hint
from aiospanner.sqlalchemy.vector import (
    approx_cosine_distance,
    approx_dot_product,
    approx_euclidean_distance,
    cosine_distance,
    euclidean_distance,
)

pytestmark = pytest.mark.integration

NEIGHBORS_INDEX = "ix_neighbors_embedding"


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    active: Mapped[bool | None] = mapped_column(Boolean)
    balance: Mapped[decimal.Decimal | None] = mapped_column(Numeric)
    meta: Mapped[dict | None] = mapped_column(JSON)
    tags: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    uid: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    data: Mapped[bytes | None] = mapped_column(LargeBinary)
    created: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    ratio: Mapped[float | None] = mapped_column(FLOAT32)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(3))
    posts: Mapped[list["Post"]] = relationship(back_populates="user", cascade="all, delete")

    __table_args__ = (CheckConstraint("balance >= 0", name="ck_users_balance"),)


class Post(Base):
    __tablename__ = "posts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    user: Mapped[User] = relationship(back_populates="posts")

    __table_args__ = (Index("ix_posts_title", "title", spanner_storing=["body"]),)


counters = Table(
    "counters",
    Base.metadata,
    Column("name", String(20), primary_key=True),
    Column("value", BigInteger, nullable=False),
)

ticket_seq = Sequence("ticket_seq")
tickets = Table(
    "tickets",
    Base.metadata,
    Column("id", BigInteger, ticket_seq, primary_key=True),
    Column("note", String(20)),
)

events = Table(
    "events",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("event_id", BigInteger, primary_key=True, autoincrement=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("double", BigInteger, Computed("event_id * 2")),
    spanner_interleave_in="users",
    spanner_interleave_on_delete_cascade=True,
    spanner_row_deletion_policy=("at", 30),
)


measures = Table(
    "measures",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("r", REAL),
)

# In its own MetaData: only the vector index tests create it.
vector_metadata = MetaData()
neighbors = Table(
    "neighbors",
    vector_metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("note", String(20)),
    Column("embedding", Vector(3), nullable=False),
    Index(
        NEIGHBORS_INDEX,
        "embedding",
        spanner_vector=True,
        spanner_distance_type="COSINE",
        spanner_tree_depth=2,
        spanner_num_leaves=4,
        spanner_storing=["note"],
    ),
)


@pytest_asyncio.fixture(params=["native", "threaded"])
async def engine(
    request: pytest.FixtureRequest, spanner_pg_database_path
) -> AsyncIterator[AsyncEngine]:
    url = f"spanner+aiospanner:///{spanner_pg_database_path}?backend={request.param}&dialect=postgresql"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def test_orm_round_trip(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as session, session.begin():
        ada = User(
            name="ada",
            active=True,
            balance=decimal.Decimal("10.50"),
            meta={"k": [1, 2]},
            tags=["a", "b"],
            uid=uuid.UUID(int=7),
            data=b"\x00\xff",
            ratio=0.5,
            embedding=[1.0, 0.0, 0.0],
        )
        ada.posts = [Post(title="hello", body="x"), Post(title="world")]
        session.add(ada)
        await session.flush()
        assert ada.id is not None  # identity value returned with RETURNING
        assert all(post.id is not None for post in ada.posts)

    async with sessions() as session:
        loaded = await session.scalar(
            select(User).options(selectinload(User.posts)).where(User.name == "ada")
        )
        assert loaded is not None
        assert loaded.balance == decimal.Decimal("10.50")
        assert loaded.meta == {"k": [1, 2]}
        assert loaded.tags == ["a", "b"]
        assert loaded.uid == uuid.UUID(int=7)
        assert loaded.data == b"\x00\xff"
        assert loaded.created is not None
        assert loaded.created.tzinfo is not None
        assert loaded.ratio == 0.5
        assert loaded.embedding == [1.0, 0.0, 0.0]
        assert sorted(p.title for p in loaded.posts) == ["hello", "world"]

    async with sessions() as session, session.begin():
        user = await session.scalar(select(User).where(User.name == "ada"))
        user.active = False
        await session.delete(user)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Post)) == 0


async def test_real_column_compares_with_its_own_precision(engine: AsyncEngine) -> None:
    # `real` is a 4-byte float: a FLOAT64 parameter would widen the column and
    # 0.1 would match no row.
    async with engine.begin() as conn:
        await conn.execute(insert(measures), [{"id": 1, "r": 0.1}])
        found = await conn.execute(select(measures.c.id).where(measures.c.r == 0.1))
        assert found.scalars().all() == [1]


async def test_multi_row_insert_types_every_parameter(engine: AsyncEngine) -> None:
    rows = [
        {
            "name": f"u{i}",
            "balance": decimal.Decimal(i) / 4,
            "meta": {"n": i},
            "tags": [str(i)],
            "embedding": [float(i), 0.0, 1.0],
        }
        for i in range(5)
    ]
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(User).returning(User.id, User.name, sort_by_parameter_order=True), rows
        )
        assert [name for _, name in result.all()] == [f"u{i}" for i in range(5)]
        stored = await conn.execute(
            select(User.balance, User.meta, User.embedding).order_by(User.name)
        )
        assert stored.all()[3] == (decimal.Decimal("0.75"), {"n": 3}, [3.0, 0.0, 1.0])


async def test_core_expressions(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            insert(User),
            [{"name": f"u{i}", "balance": decimal.Decimal(i)} for i in range(6)],
        )
        rows = await conn.execute(
            select(User.name)
            .where(
                User.name.ilike("U%"),
                User.name.regexp_match("^u[0-3]$"),
                User.balance.between(1, 5),
                (User.balance % 2) == 1,
                User.name.in_(["u1", "u3", "zz"]),
                User.active.is_distinct_from(True),
            )
            .order_by(User.name)
        )
        assert rows.scalars().all() == ["u1", "u3"]
        assert (await conn.execute(select(User.id).where(User.name.in_([])))).all() == []
        offset_only = await conn.execute(select(User.name).order_by(User.name).offset(4))
        assert offset_only.scalars().all() == ["u4", "u5"]
        assert await conn.scalar(select(func.count()).select_from(User)) == 6
        assert await conn.scalar(select(func.length("abc"))) == 3
        assert await conn.scalar(select(func.char_length("abcd"))) == 4


async def test_update_and_delete_without_where(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(User), [{"name": "a"}, {"name": "b"}])
        await conn.execute(update(User).values(active=True))
        assert await conn.scalar(select(func.count()).where(User.active)) == 2
        await conn.execute(delete(User))
        assert await conn.scalar(select(func.count()).select_from(User)) == 0


async def test_upsert_on_conflict(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(counters), [{"name": "hits", "value": 1}])
        statement = pg_insert(counters)
        statement = statement.on_conflict_do_update(
            index_elements=[counters.c.name], set_={"value": statement.excluded.value}
        )
        await conn.execute(statement, [{"name": "hits", "value": 5}, {"name": "new", "value": 2}])
        rows = await conn.execute(select(counters.c.name, counters.c.value).order_by("name"))
        assert rows.all() == [("hits", 5), ("new", 2)]
        ignore = pg_insert(counters).on_conflict_do_nothing(index_elements=[counters.c.name])
        await conn.execute(ignore, [{"name": "hits", "value": 99}])
        assert await conn.scalar(select(counters.c.value).where(counters.c.name == "hits")) == 5


async def test_sequence_and_identity(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        first = await conn.scalar(insert(tickets).values(note="a").returning(tickets.c.id))
        second = await conn.scalar(insert(tickets).values(note="b").returning(tickets.c.id))
        assert first is not None
        assert second is not None
        assert first != second
        assert await conn.scalar(select(ticket_seq.next_value())) is not None


async def test_force_index_and_statement_hint(engine: AsyncEngine) -> None:
    posts = Post.__table__
    async with engine.begin() as conn:
        user = (await conn.execute(insert(User).returning(User.id), {"name": "u"})).scalar_one()
        await conn.execute(insert(Post), {"user_id": user, "title": "t", "body": "b"})
        statement = force_index(select(posts.c.title, posts.c.body), posts, "ix_posts_title")
        assert (await conn.execute(statement)).all() == [("t", "b")]
        base = force_index(select(posts.c.title), posts, "_BASE_TABLE")
        assert (await conn.execute(base)).all() == [("t",)]
        hinted = statement_hint(select(posts.c.title), "USE_ADDITIONAL_PARALLELISM=TRUE")
        assert (await conn.execute(hinted)).all() == [("t",)]
    # The emulator implements only some statement hints.
    async with engine.connect() as conn:
        with pytest.raises(exc.ProgrammingError, match="Unsupported hint"):
            await conn.execute(statement_hint(select(posts.c.title), "OPTIMIZER_VERSION=7"))


async def test_exact_vector_search(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            insert(User),
            [
                {"name": "x", "embedding": [1.0, 0.0, 0.0]},
                {"name": "y", "embedding": [0.0, 1.0, 0.0]},
                {"name": "z", "embedding": [0.9, 0.1, 0.0]},
            ],
        )
        query = [1.0, 0.0, 0.0]
        nearest = await conn.execute(
            select(User.name).order_by(cosine_distance(User.embedding, query)).limit(2)
        )
        assert nearest.scalars().all() == ["x", "z"]
        distance = await conn.scalar(
            select(euclidean_distance(User.embedding, query)).where(User.name == "y")
        )
        assert distance == pytest.approx(2**0.5, rel=1e-5)


async def test_vector_index_is_created_reflected_and_dropped(engine: AsyncEngine) -> None:
    def reflect(sync_conn) -> tuple[list, list]:
        return (
            sync_conn.dialect.get_vector_indexes(sync_conn, "neighbors"),
            inspect(sync_conn).get_indexes("neighbors"),
        )

    async with engine.begin() as conn:
        await conn.run_sync(vector_metadata.create_all)
    # INFORMATION_SCHEMA queries cannot run in a read-write transaction: use single-use reads.
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        kinds = (
            await conn.execute(
                text(
                    "SELECT index_type, index_state FROM information_schema.indexes "
                    "WHERE index_name = :name"
                ),
                {"name": NEIGHBORS_INDEX},
            )
        ).all()
        vector_indexes, indexes = await conn.run_sync(reflect)

    assert kinds == [("ScaNN", "READ_WRITE")]
    assert vector_indexes == [
        {"name": NEIGHBORS_INDEX, "column_names": ["embedding"], "storing": ["note"]}
    ]
    assert indexes == []  # a vector index is not one of the table's ordinary indexes

    (index,) = neighbors.indexes
    async with engine.begin() as conn:
        await conn.run_sync(index.drop)
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        assert await conn.run_sync(reflect) == ([], [])


@pytest.mark.parametrize(
    ("approx_distance", "nearest"),
    [
        (approx_cosine_distance, [1, 3]),
        (approx_euclidean_distance, [1, 3]),
        (approx_dot_product, [2, 3]),  # ascending: the smallest product first
    ],
)
async def test_approximate_vector_search(engine: AsyncEngine, approx_distance, nearest) -> None:
    query = [1.0, 0.0, 0.0]
    statement = force_index(
        select(neighbors.c.id)
        .order_by(approx_distance(neighbors.c.embedding, query, num_leaves_to_search=4))
        .limit(2),
        neighbors,
        NEIGHBORS_INDEX,
    )
    async with engine.begin() as conn:
        await conn.run_sync(vector_metadata.create_all)
        await conn.execute(
            insert(neighbors),
            [
                {"id": 1, "note": "x", "embedding": [1.0, 0.0, 0.0]},
                {"id": 2, "note": "y", "embedding": [0.0, 1.0, 0.0]},
                {"id": 3, "note": "z", "embedding": [0.9, 0.1, 0.0]},
            ],
        )
    async with engine.connect() as conn:
        assert (await conn.scalars(statement)).all() == nearest
        distance = await conn.scalar(
            select(
                approx_cosine_distance(neighbors.c.embedding, query, num_leaves_to_search=4)
            ).where(neighbors.c.id == 3)
        )
    assert distance == pytest.approx(1 - 0.9 / 0.82**0.5, rel=1e-4)


async def test_reflection_round_trip(engine: AsyncEngine) -> None:
    def reflect(sync_conn):
        reflected = MetaData()
        reflected.reflect(sync_conn)
        inspector = inspect(sync_conn)
        return reflected, inspector.get_sequence_names(), inspector.get_table_names()

    async with engine.connect() as conn:
        reflected, sequences, names = await conn.run_sync(reflect)

    assert sorted(names) == ["counters", "events", "measures", "posts", "tickets", "users"]
    assert sequences == ["ticket_seq"]
    users = reflected.tables["users"]
    assert [c.name for c in users.primary_key] == ["id"]
    assert str(users.c.name.type) == "STRING(length=50)" or users.c.name.type.length == 50
    assert users.c.balance.type.__class__.__name__ == "NUMERIC"
    assert users.c.embedding.type.__class__.__name__ == "Vector"
    assert users.c.embedding.type.dimensions == 3
    assert users.c.ratio.type.__class__.__name__ == "FLOAT32"
    assert users.c.id.nullable is False
    (check,) = (c for c in users.constraints if isinstance(c, CheckConstraint))
    assert check.name == "ck_users_balance"
    # A unique constraint is a unique index here: IS_NULL_FILTERED is always NO.
    assert {(i.name, i.unique) for i in users.indexes} == {("uq_users_name", True)}

    posts = reflected.tables["posts"]
    (foreign_key,) = posts.foreign_key_constraints
    assert foreign_key.ondelete == "CASCADE"
    (title_index,) = posts.indexes
    assert title_index.name == "ix_posts_title"
    assert title_index.dialect_options["spanner"]["storing"] == ["body"]

    events_table = reflected.tables["events"]
    options = events_table.dialect_options["spanner"]
    assert options["interleave_in"] == "users"
    assert options["interleave_on_delete_cascade"] is True
    assert options["row_deletion_policy"] == ("at", 30)
    assert events_table.c.double.computed is not None
    assert events_table.c.double.computed.persisted is True


async def test_has_table_and_create_all_checkfirst(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        assert await conn.run_sync(lambda c: inspect(c).has_table("users"))
        assert not await conn.run_sync(lambda c: inspect(c).has_table("nope"))
        await conn.run_sync(Base.metadata.create_all)  # checkfirst: a no-op


async def test_dialect_mismatch_is_reported_at_connect(spanner_pg_database_path) -> None:
    engine = create_async_engine(f"spanner+aiospanner:///{spanner_pg_database_path}")
    try:
        with pytest.raises(exc.ArgumentError, match=r"add \?dialect=postgresql"):
            async with engine.connect():
                pass
    finally:
        await engine.dispose()


async def test_raw_sql_with_dollar_parameters(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(counters), [{"name": "n", "value": 3}])
        result = await conn.execute(
            text("SELECT value FROM counters WHERE name = :name"), {"name": "n"}
        )
        assert result.scalar_one() == 3
