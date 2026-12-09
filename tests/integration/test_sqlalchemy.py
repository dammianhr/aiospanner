import asyncio
import contextlib
import datetime as dt
import decimal
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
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
    delete,
    event,
    exc,
    func,
    insert,
    inspect,
    literal,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    aliased,
    mapped_column,
    relationship,
    selectinload,
)

from aiospanner import ReadWriteTransaction, TransactionAbortedError
from aiospanner.sqlalchemy import ARRAY, Vector, force_index, run_transaction, statement_hint

pytestmark = pytest.mark.integration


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
    Column("name", String(20), primary_key=True),
    Column("value", BigInteger, nullable=False),
)

ticket_seq = Sequence("ticket_seq")
tickets = Table(
    "tickets",
    Base.metadata,
    Column("id", Integer, ticket_seq, primary_key=True),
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


@pytest_asyncio.fixture(params=["native", "threaded"])
async def engine(
    request: pytest.FixtureRequest, spanner_database_path
) -> AsyncIterator[AsyncEngine]:
    url = f"spanner+aiospanner:///{spanner_database_path}?backend={request.param}"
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
            seen=dt.datetime(2026, 1, 2, 3, 4, 5),
            embedding=[1.0, 0.0, 0.0],
        )
        ada.posts = [Post(title="hello", body="x"), Post(title="world")]
        session.add(ada)
        await session.flush()
        assert ada.id is not None  # identity value returned with THEN RETURN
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
        assert loaded.seen == dt.datetime(2026, 1, 2, 3, 4, 5)
        assert loaded.created is not None
        assert loaded.created.tzinfo is not None
        assert loaded.embedding == [1.0, 0.0, 0.0]
        assert sorted(p.title for p in loaded.posts) == ["hello", "world"]

    async with sessions() as session, session.begin():
        user = await session.scalar(select(User).where(User.name == "ada"))
        user.active = False
        await session.delete(user)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Post)) == 0


async def test_core_expressions(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(User).returning(User.id, User.name),
            [{"name": f"u{i}", "balance": decimal.Decimal(i)} for i in range(6)],
        )
        assert len(result.all()) == 6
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
        assert await conn.scalar(select(7 // 2)) == 3
        updated = await conn.execute(update(User).where(User.name == "u0").values(active=True))
        assert updated.rowcount == 1
        deleted = await conn.execute(delete(Post))  # rendered with WHERE TRUE
        assert deleted.rowcount == 0


async def test_executemany_and_text(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(counters), [{"name": f"c{i}", "value": i} for i in range(700)])
        total = await conn.scalar(
            text("SELECT SUM(value) FROM counters WHERE value >= :low"), {"low": 0}
        )
        assert total == sum(range(700))
        await conn.exec_driver_sql("UPDATE counters SET value = 0 WHERE name = 'c1'")
        assert await conn.scalar(select(counters.c.value).where(counters.c.name == "c1")) == 0


async def test_rollback_and_unique_constraint(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as session:
        session.add(User(name="temp"))
        await session.flush()
        await session.rollback()
    async with sessions() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(User)) == 0
        session.add(User(name="dup"))
    with pytest.raises(exc.IntegrityError):
        async with sessions() as session, session.begin():
            session.add(User(name="dup"))


async def test_run_transaction_retries_aborts(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(insert(counters).values(name="hits", value=0))
    attempts = 0

    async def increment(session: AsyncSession) -> None:
        nonlocal attempts
        attempts += 1
        current = await session.scalar(select(counters.c.value).where(counters.c.name == "hits"))
        await asyncio.sleep(0.01)
        await session.execute(
            update(counters).where(counters.c.name == "hits").values(value=current + 1)
        )

    await asyncio.gather(*(run_transaction(sessions, increment) for _ in range(4)))
    async with engine.connect() as conn:
        assert await conn.scalar(select(counters.c.value)) == 4
    assert attempts > 4

    async def touch(conn) -> int:
        return (await conn.execute(update(counters).values(value=0))).rowcount

    assert await run_transaction(engine, touch) == 1


async def test_abort_without_retry_is_reported(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(counters).values(name="x", value=0))
    errors: list[exc.OperationalError] = []

    async def increment(conn) -> None:
        try:
            await conn.execute(update(counters).values(value=counters.c.value + 1))
            await conn.commit()
        except exc.OperationalError as error:
            errors.append(error)
            await conn.rollback()

    async with engine.connect() as first, engine.connect() as second:
        # Both read the row before either writes it, so the writes conflict;
        # two blind writes would both commit on Cloud Spanner.
        for conn in (first, second):
            try:
                await conn.scalar(select(counters.c.value))
            except exc.OperationalError as error:
                errors.append(error)
                await conn.rollback()
        await asyncio.gather(increment(first), increment(second))
    assert errors
    assert all(isinstance(error.orig, TransactionAbortedError) for error in errors)


async def test_read_only_and_autocommit(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        ro = await conn.execution_options(read_only=True)
        assert await ro.scalar(select(func.count()).select_from(User)) == 0
        with pytest.raises(exc.ProgrammingError, match="read-only"):
            await ro.execute(insert(counters).values(name="no", value=1))
        await ro.rollback()
    extra = MetaData()
    Table("ro_extra", extra, Column("id", BigInteger, primary_key=True, autoincrement=False))
    async with engine.connect() as conn:
        ro = await conn.execution_options(read_only=True)
        with pytest.raises(exc.ProgrammingError, match="cannot run DDL"):
            await ro.run_sync(extra.create_all)
        await ro.rollback()
    async with engine.connect() as conn:
        assert not await conn.run_sync(lambda sync: inspect(sync).has_table("ro_extra"))
    async with engine.connect() as conn:
        auto = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await auto.execute(insert(counters).values(name="auto", value=1))
    async with engine.connect() as conn:
        assert await conn.scalar(select(counters.c.value).where(counters.c.name == "auto")) == 1
    async with engine.connect() as conn:
        stale = await conn.execution_options(
            read_only=True, staleness={"exact_staleness": dt.timedelta(seconds=0)}
        )
        assert await stale.scalar(select(func.count()).select_from(counters)) == 1


async def test_ddl_rules(engine: AsyncEngine) -> None:
    extra = MetaData()
    Table("extra", extra, Column("id", BigInteger, primary_key=True, autoincrement=False))
    async with engine.begin() as conn:
        await conn.run_sync(extra.create_all)
        await conn.execute(text("INSERT INTO extra (id) VALUES (1)"))
    with pytest.raises(exc.ProgrammingError, match="DDL and DML"):
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO extra (id) VALUES (2)"))
            await conn.execute(text("CREATE INDEX ix_extra ON extra (id)"))
            await conn.execute(select(1))
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM extra")) == 1


async def test_sequences_and_hints(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(tickets).values(note="a"))
        await conn.execute(insert(tickets).values(note="b"))
        ids = (await conn.execute(select(tickets.c.id))).scalars().all()
        assert len(set(ids)) == 2
        await conn.execute(insert(Post.__table__.metadata.tables["users"]).values(name="h"))
        hinted = force_index(select(Post.title), Post.__table__, "ix_posts_title")
        hinted = statement_hint(hinted, "USE_ADDITIONAL_PARALLELISM=TRUE")
        assert (await conn.execute(hinted)).all() == []
    # The emulator implements only some statement hints.
    async with engine.connect() as conn:
        with pytest.raises(exc.ProgrammingError, match="Unsupported hint"):
            await conn.execute(statement_hint(select(Post.title), "OPTIMIZER_VERSION=7"))


async def test_force_index_on_aliases(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        user_id = await conn.scalar(insert(User).values(name="alias").returning(User.id))
        await conn.execute(insert(Post).values(user_id=user_id, title="t1", body="b1"))

        p = aliased(Post, name="p")
        orm_hinted = force_index(select(p.title, p.body), p, "ix_posts_title")
        assert (await conn.execute(orm_hinted)).all() == [("t1", "b1")]

        posts = Post.__table__.alias("select")
        joined = force_index(
            select(posts.c.title, User.name).join_from(posts, User, posts.c.user_id == User.id),
            posts,
            "ix_posts_title",
        )
        assert (await conn.execute(joined)).all() == [("t1", "alias")]


async def test_reflection(engine: AsyncEngine) -> None:
    def reflect(sync_conn):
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
        await conn.run_sync(lambda c: reflected.reflect(c))

    assert info["tables"] == ["counters", "events", "posts", "tickets", "users"]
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
    assert set(reflected.tables) == {"counters", "events", "posts", "tickets", "users"}


async def test_connect_args_complete_the_url(spanner_database_path) -> None:
    engine = create_async_engine(
        f"spanner+aiospanner:///{spanner_database_path}?backend=threaded",
        connect_args={"max_workers": 2},
    )
    try:
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            assert raw.driver_connection.backend.config.max_workers == 2
            assert await conn.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


async def test_unknown_connect_arg_is_reported(spanner_database_path) -> None:
    engine = create_async_engine(
        f"spanner+aiospanner:///{spanner_database_path}", connect_args={"credentails": object()}
    )
    try:
        with pytest.raises(exc.InterfaceError, match="invalid connection option"):
            async with engine.connect():
                pass
    finally:
        await engine.dispose()


async def test_reflection_asks_information_schema_once(engine: AsyncEngine) -> None:
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    def reflect(sync_conn) -> None:
        MetaData().reflect(sync_conn, views=True)

    async with engine.connect() as conn:
        await conn.run_sync(reflect)

    names = [s for s in statements if "TABLE_TYPE = " in s]
    indexes = [s for s in statements if "INFORMATION_SCHEMA.INDEXES" in s]
    assert len(names) == 2  # base tables and views, however many get_multi_* methods run
    assert len(indexes) == 1  # shared by indexes and unique constraints


async def test_cached_index_reflection_is_not_changed_by_callers(engine: AsyncEngine) -> None:
    def reflect(sync_conn) -> tuple[dict, dict]:
        inspector = inspect(sync_conn)
        first = inspector.get_multi_indexes()
        for entries in first.values():
            for entry in entries:
                entry["column_names"].append("changed by the caller")
                entry["dialect_options"]["changed"] = True
                entry["dialect_options"].get("spanner_storing", []).append("changed")
        return inspector.get_multi_unique_constraints(), inspector.get_multi_indexes()

    async with engine.connect() as conn:
        uniques, second = await conn.run_sync(reflect)

    storing = [e["dialect_options"].get("spanner_storing") for e in second[(None, "posts")]]
    assert ["body"] in storing  # the index with STORING columns is part of the check
    for key, entries in second.items():
        for entry in entries:
            assert "changed by the caller" not in entry["column_names"]
            assert "changed" not in entry["dialect_options"]
            assert "changed" not in entry["dialect_options"].get("spanner_storing", [])
            assert "_null_filtered" not in entry
        unique_names = {u["name"] for u in uniques[key]}
        assert unique_names == {e["name"] for e in entries if "duplicates_constraint" in e}


async def test_inspector_caches_existence_checks_until_cleared(engine: AsyncEngine) -> None:
    def check(sync_conn) -> tuple[bool, bool, bool, bool]:
        inspector = inspect(sync_conn)
        before = inspector.has_table("late")
        sync_conn.exec_driver_sql("CREATE TABLE late (id INT64 NOT NULL) PRIMARY KEY (id)")
        sync_conn.commit()
        cached = inspector.has_table("late")  # same inspector: answered from its cache
        direct = sync_conn.dialect.has_table(sync_conn, "late")  # what create_all() asks
        inspector.clear_cache()
        return before, cached, direct, inspector.has_table("late")

    async with engine.connect() as conn:
        assert await conn.run_sync(check) == (False, False, True, True)


async def test_vector_indexes_are_reflected_apart_from_indexes(engine: AsyncEngine) -> None:
    def reflect(sync_conn) -> tuple[list, list]:
        dialect = sync_conn.dialect
        return dialect.get_vector_indexes(sync_conn, "docs"), inspect(sync_conn).get_indexes("docs")

    async with engine.connect() as conn:
        auto = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await auto.exec_driver_sql(
            "CREATE TABLE docs (id INT64 NOT NULL, title STRING(50), "
            "embedding ARRAY<FLOAT32>(vector_length=>3) NOT NULL) PRIMARY KEY (id)"
        )
        await auto.exec_driver_sql(
            "CREATE VECTOR INDEX docs_embedding ON docs (embedding) "
            "STORING (title) OPTIONS (distance_type = 'COSINE')"
        )
        vector, regular = await auto.run_sync(reflect)

    assert vector == [
        {"name": "docs_embedding", "column_names": ["embedding"], "storing": ["title"]}
    ]
    assert regular == []


@contextlib.asynccontextmanager
async def aborting_commits(engine: AsyncEngine, count: int = 1):
    """Make the first ``count`` read-write transactions of the engine abort at commit.

    The emulator cannot be told which of two conflicting transactions to abort,
    so the abort is injected: the real transaction runs, is rolled back, and
    its commit raises. Yields the ``(retry_of, transaction)`` of every begin.
    """
    async with engine.connect() as conn:
        backend = (await conn.get_raw_connection()).driver_connection.backend
    original = backend.begin
    begun: list[tuple[bytes | None, ReadWriteTransaction]] = []

    async def begin(options=None, *, retry_of=None) -> ReadWriteTransaction:
        txn = await original(options, retry_of=retry_of)
        begun.append((retry_of, txn))
        if len(begun) <= count:

            async def commit():
                await txn.rollback()
                raise TransactionAbortedError("injected abort", retry_delay=0)

            txn.commit = commit
        return txn

    backend.begin = begin
    try:
        yield begun
    finally:
        del backend.begin


async def _insert_linked(executor) -> None:  # an AsyncSession or an AsyncConnection
    await executor.execute(insert(counters).values(name="linked", value=1))


def _previous_transaction_id(txn: ReadWriteTransaction) -> bytes:
    """What the client will send to Spanner as the transaction this one retries."""
    options = txn._txn._build_transaction_options_pb()
    return options.read_write.multiplexed_session_previous_transaction_id


@pytest.mark.parametrize("target", ["sessionmaker", "callable", "engine"])
async def test_run_transaction_links_the_retry_to_the_aborted_transaction(
    engine: AsyncEngine, target: str
) -> None:
    targets = {
        "sessionmaker": async_sessionmaker(engine, expire_on_commit=False),
        "callable": lambda: AsyncSession(engine),  # any session factory works
        "engine": engine,
    }
    async with aborting_commits(engine) as begun:
        await run_transaction(targets[target], _insert_linked)
        async with engine.begin() as conn:  # unrelated work afterwards
            await conn.execute(update(counters).values(value=2))

    (first_retry_of, first), (second_retry_of, second), (third_retry_of, _) = begun
    assert first_retry_of is None
    assert first.transaction_id is not None
    assert second_retry_of == first.transaction_id
    # Read from the options the client builds for Spanner, not from the
    # attribute aiospanner sets: a renamed client attribute must fail here.
    assert _previous_transaction_id(second) == first.transaction_id
    assert third_retry_of is None  # the link does not leak into later transactions
    async with engine.connect() as conn:
        assert (await conn.execute(select(counters.c.name, counters.c.value))).all() == [
            ("linked", 2)
        ]


async def test_run_transaction_stops_at_max_attempts(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with aborting_commits(engine, count=5) as begun:
        with pytest.raises(exc.OperationalError) as raised:
            await run_transaction(sessions, _insert_linked, max_attempts=3)
    assert isinstance(raised.value.orig, TransactionAbortedError)
    assert len(begun) == 3
    assert [retry_of is not None for retry_of, _ in begun] == [False, True, True]


async def test_run_transaction_stops_at_the_timeout(engine: AsyncEngine) -> None:
    async with aborting_commits(engine, count=5) as begun:
        with pytest.raises(exc.OperationalError):
            await run_transaction(engine, _insert_linked, timeout=-1)
    assert len(begun) == 1  # the deadline had passed: the first abort is raised


async def test_isolation_level_follows_the_execution_option(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        assert await conn.get_isolation_level() == "SERIALIZABLE"
        repeatable = await conn.execution_options(isolation_level="REPEATABLE READ")
        assert await repeatable.get_isolation_level() == "REPEATABLE READ"
    async with engine.connect() as conn:
        auto = await conn.execution_options(isolation_level="AUTOCOMMIT")
        assert await auto.get_isolation_level() == "AUTOCOMMIT"
    async with engine.connect() as conn:  # the pool reset the level
        assert await conn.get_isolation_level() == "SERIALIZABLE"


async def test_pre_ping_does_not_open_a_transaction(spanner_database_path) -> None:
    engine = create_async_engine(
        f"spanner+aiospanner:///{spanner_database_path}", pool_pre_ping=True
    )
    try:
        for _ in range(2):  # the second checkout pings the pooled connection
            async with engine.connect() as conn:
                raw = await conn.get_raw_connection()
                assert not raw.driver_connection.in_transaction
                assert await conn.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


async def test_inspector_existence_checks_and_view_definition(engine: AsyncEngine) -> None:
    def inspect_schema(sync_conn) -> dict:
        inspector = inspect(sync_conn)
        return {
            "index": inspector.has_index("posts", "ix_posts_title"),
            "no index": inspector.has_index("posts", "missing"),
            "sequence": inspector.has_sequence("missing_sequence"),
            "view": inspector.get_view_definition("recent_posts"),
        }

    async with engine.connect() as conn:
        auto = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await auto.exec_driver_sql(
            "CREATE VIEW recent_posts SQL SECURITY INVOKER AS "
            "SELECT posts.id FROM posts WHERE posts.id > 0"
        )
        found = await auto.run_sync(inspect_schema)

        def missing_view(sync_conn) -> None:
            inspect(sync_conn).get_view_definition("no_such_view")

        with pytest.raises(exc.NoSuchTableError):
            await auto.run_sync(missing_view)

    assert (found["index"], found["no index"], found["sequence"]) == (True, False, False)
    assert "posts.id" in found["view"]


async def test_drop_all_drops_tables_that_have_indexes(engine: AsyncEngine) -> None:
    # Spanner refuses DROP TABLE while indexes exist: the dialect drops them first.
    scratch = MetaData()
    Table(
        "scratch_indexed",
        scratch,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("code", String(10), unique=True),
        Column("label", String(10)),
        Index("scratch_indexed_by_label", "label"),
    )
    async with engine.begin() as conn:
        await conn.run_sync(scratch.create_all)
    async with engine.begin() as conn:
        await conn.run_sync(scratch.drop_all)
    async with engine.connect() as conn:
        assert not await conn.run_sync(lambda sync: inspect(sync).has_table("scratch_indexed"))


async def test_offset_without_limit(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(User), [{"name": f"o{i}"} for i in range(4)])
        names = await conn.execute(select(User.name).order_by(User.name).offset(3))
        assert names.scalars().all() == ["o3"]


@pytest.mark.parametrize(
    ("left", "right"), [(7, 2), (-7, 2), (7, -2), (-7, -2), (6, 3), (-6, 3), (0, 5)]
)
async def test_integer_floor_division_rounds_down_like_python(
    engine: AsyncEngine, left: int, right: int
) -> None:
    async with engine.connect() as conn:
        value = await conn.scalar(select(literal(left, BigInteger) // literal(right, BigInteger)))
    assert value == left // right


MIXED_CASE_SCHEMA = [
    "CREATE TABLE Singers (SingerId INT64 NOT NULL, Name STRING(64)) PRIMARY KEY (SingerId)",
    "CREATE INDEX SingersByName ON Singers (Name)",
    """CREATE TABLE Albums (
        AlbumId INT64 NOT NULL,
        SingerId INT64,
        CONSTRAINT FK_AlbumSinger FOREIGN KEY (SingerId) REFERENCES Singers (SingerId) NOT ENFORCED,
    ) PRIMARY KEY (AlbumId)""",
]


async def test_reflection_ignores_the_case_of_names(spanner_database_factory) -> None:
    path = await spanner_database_factory(MIXED_CASE_SCHEMA)
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    try:

        def reflect(sync_conn):
            insp = inspect(sync_conn)
            reflected = MetaData()
            albums = Table("albums", reflected, autoload_with=sync_conn)
            return {
                "has_table": insp.has_table("singers"),
                "has_index": insp.has_index("SINGERS", "singersbyname"),
                "columns": [c.name for c in albums.columns],
                "fks": [
                    fk.dialect_options["spanner"]["not_enforced"]
                    for fk in albums.foreign_key_constraints
                ],
                "singers": sorted(reflected.tables),
            }

        async with engine.connect() as conn:
            info = await conn.run_sync(reflect)
    finally:
        await engine.dispose()
        await spanner_database_factory.drop(path)

    assert info["has_table"] is True
    assert info["has_index"] is True
    assert info["columns"] == ["AlbumId", "SingerId"]
    assert info["fks"] == [True]
    assert info["singers"] == ["Singers", "albums"]
