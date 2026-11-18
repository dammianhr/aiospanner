"""The SQLAlchemy dialect on real Spanner: DDL, ORM, retries and reflection.

The models mirror ``tests/integration/test_sqlalchemy.py``, so the reflection
assertions can be compared with what the emulator reports.
"""

import asyncio
import datetime as dt
import decimal
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Connection,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    Sequence,
    String,
    Table,
    Text,
    Uuid,
    func,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, selectinload

from aiospanner import DatabasePath
from aiospanner.sqlalchemy import ARRAY, Vector, run_transaction

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]
TABLES = ["counters", "events", "posts", "tickets", "users"]

Factory = Callable[..., Awaitable[DatabasePath]]


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    active: Mapped[bool | None] = mapped_column(Boolean)
    balance: Mapped[decimal.Decimal | None] = mapped_column(Numeric)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    tags: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    uid: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    data: Mapped[bytes | None] = mapped_column(LargeBinary)
    created: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    seen: Mapped[dt.datetime | None] = mapped_column(DateTime)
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
    Column("name", String(64), primary_key=True),
    Column("value", BigInteger, nullable=False),
)

tickets = Table(
    "tickets",
    Base.metadata,
    Column("id", Integer, Sequence("ticket_seq"), primary_key=True),
    Column("note", String(20)),
)

events = Table(
    "events",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("event_id", BigInteger, primary_key=True, autoincrement=False),
    Column("at", DateTime(timezone=True), nullable=False),
    spanner_interleave_in="users",
    spanner_interleave_on_delete_cascade=True,
    spanner_row_deletion_policy=("at", 30),
)


def _url(path: DatabasePath, backend: str) -> str:
    return f"spanner+aiospanner:///{path}?backend={backend}"


@pytest_asyncio.fixture(scope="module")
async def sqla_path(cloud_database_factory: Factory) -> DatabasePath:
    path = await cloud_database_factory(())
    engine = create_async_engine(_url(path, "native"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()
    return path


@pytest_asyncio.fixture(scope="module", params=BACKENDS)
async def engine(
    request: pytest.FixtureRequest, sqla_path: DatabasePath
) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(_url(sqla_path, request.param))
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(scope="module")
async def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def _backend(engine: AsyncEngine) -> str:
    return str(engine.url.query["backend"])


async def test_create_all_is_idempotent(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)  # every table exists: no DDL is sent
        names = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names())
    assert names == TABLES


async def test_orm_round_trip(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    name = f"ada-{_backend(engine)}"
    async with sessions() as session, session.begin():
        ada = User(
            name=name,
            active=True,
            balance=decimal.Decimal("10.50"),
            meta={"k": [1, 2]},
            tags=["a", "b"],
            uid=uuid.UUID(int=7),
            data=b"\x00\xff",
            seen=dt.datetime(2026, 1, 2, 3, 4, 5),
            embedding=[1.0, 0.0, 0.0],
        )
        ada.posts = [Post(title=f"hello-{name}", body="x"), Post(title=f"world-{name}")]
        session.add(ada)
        await session.flush()
        assert ada.id is not None  # identity value returned with THEN RETURN
        assert all(post.id is not None for post in ada.posts)
        user_id = ada.id

    async with sessions() as session:
        loaded = await session.scalar(
            select(User).options(selectinload(User.posts)).where(User.name == name)
        )
        assert loaded is not None
        assert loaded.id == user_id
        assert loaded.balance == decimal.Decimal("10.50")
        assert loaded.meta == {"k": [1, 2]}
        assert loaded.tags == ["a", "b"]
        assert loaded.uid == uuid.UUID(int=7)
        assert loaded.data == b"\x00\xff"
        assert loaded.seen == dt.datetime(2026, 1, 2, 3, 4, 5)
        assert loaded.created is not None
        assert loaded.created.tzinfo is not None
        assert loaded.embedding == [1.0, 0.0, 0.0]
        assert sorted(p.title for p in loaded.posts) == [f"hello-{name}", f"world-{name}"]

    async with sessions() as session, session.begin():
        user = await session.scalar(select(User).where(User.name == name))
        assert user is not None
        await session.delete(user)
    async with sessions() as session:
        remaining = await session.scalar(
            select(func.count()).select_from(Post).where(Post.user_id == user_id)
        )
        assert remaining == 0


async def test_sequence_values_are_unique(engine: AsyncEngine) -> None:
    note = _backend(engine)
    async with engine.begin() as conn:
        await conn.execute(insert(tickets), [{"note": note}, {"note": note}, {"note": note}])
    async with engine.connect() as conn:
        ids = (await conn.execute(select(tickets.c.id).where(tickets.c.note == note))).scalars()
        assert len(set(ids.all())) == 3


async def test_run_transaction_concurrent_increments(
    engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    name = f"hits-{_backend(engine)}-{uuid.uuid4().hex[:8]}"
    async with engine.begin() as conn:
        await conn.execute(insert(counters).values(name=name, value=0))

    async def increment(session: AsyncSession) -> None:
        current = await session.scalar(select(counters.c.value).where(counters.c.name == name))
        await asyncio.sleep(0.05)
        await session.execute(
            update(counters).where(counters.c.name == name).values(value=current + 1)
        )

    await asyncio.gather(*(run_transaction(sessions, increment) for _ in range(10)))
    async with engine.connect() as conn:
        assert await conn.scalar(select(counters.c.value).where(counters.c.name == name)) == 10


async def test_reflection_matches_the_emulator(engine: AsyncEngine) -> None:
    def reflect(sync_conn: Connection) -> dict[str, Any]:
        insp = inspect(sync_conn)
        return {
            "tables": sorted(insp.get_table_names()),
            "columns": {c["name"]: c for c in insp.get_columns("users")},
            "pk": insp.get_pk_constraint("users"),
            "fks": insp.get_foreign_keys("posts"),
            "indexes": insp.get_indexes("posts"),
            "uniques": insp.get_unique_constraints("users"),
            "user_indexes": insp.get_indexes("users"),
            "checks": insp.get_check_constraints("users"),
            "options": insp.get_table_options("events"),
            "sequences": insp.get_sequence_names(),
        }

    async with engine.connect() as conn:
        info = await conn.run_sync(reflect)
        reflected = MetaData()
        await conn.run_sync(lambda sync_conn: reflected.reflect(sync_conn))

    assert info["tables"] == TABLES
    assert info["pk"] == {"name": "PK_users", "constrained_columns": ["id"]}
    columns = info["columns"]
    assert columns["id"]["autoincrement"] is True
    assert "identity" in columns["id"]
    assert columns["name"]["type"].length == 50
    assert isinstance(columns["embedding"]["type"], Vector)
    assert columns["embedding"]["type"].dimensions == 3
    assert isinstance(columns["tags"]["type"], ARRAY)
    (fk,) = info["fks"]
    assert fk["referred_table"] == "users"
    assert fk["constrained_columns"] == ["user_id"]
    assert fk["options"] == {"ondelete": "CASCADE"}
    (index,) = info["indexes"]
    assert index["name"] == "ix_posts_title"
    assert index["dialect_options"] == {"spanner_storing": ["body"]}
    assert [u["column_names"] for u in info["uniques"]] == [["name"]]
    assert info["user_indexes"][0]["duplicates_constraint"] == info["uniques"][0]["name"]
    assert [c["name"] for c in info["checks"]] == ["ck_users_balance"]
    assert info["options"] == {
        "spanner_interleave_in": "users",
        "spanner_interleave_on_delete_cascade": True,
        "spanner_row_deletion_policy": ("at", 30),
    }
    assert info["sequences"] == ["ticket_seq"]
    assert set(reflected.tables) == set(TABLES)
