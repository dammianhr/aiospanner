"""Declared parameter types reach Spanner on every INSERT path.

Each path SQLAlchemy can take for an INSERT is covered: one row, executemany
without RETURNING (batch DML) and insertmanyvalues (several rows with
RETURNING, which the ORM also uses for ``add_all``). Columns whose type
Spanner cannot infer from the Python value (``FLOAT32``, ``JSON``) fail on a
path that drops the declared types, and numbers of the other kind (an ``int``
for a ``FLOAT64`` column, a ``float`` for a ``NUMERIC`` one) fail on a path
that keeps them unless they are converted.
"""

import decimal
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    bindparam,
    exc,
    insert,
    inspect,
    literal,
    select,
)
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import ARRAY, FLOAT32, Vector, force_index

pytestmark = pytest.mark.integration


class Base(DeclarativeBase):
    pass


class TypedDoc(Base):
    __tablename__ = "typed_docs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    batch: Mapped[str] = mapped_column()
    embedding: Mapped[list[float] | None] = mapped_column(Vector(3))
    single: Mapped[float | None] = mapped_column(FLOAT32)
    singles: Mapped[list[float] | None] = mapped_column(ARRAY(FLOAT32))
    doc: Mapped[Any] = mapped_column(JSON, nullable=True)


# Row 1 of column "a" in a multi-row INSERT and column "a__1" share the
# parameter name "a__1"; each must still be sent with its own type.
lookalike = Table(
    "typed_lookalike",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("a", String(10)),
    Column("a__1", JSON),
)

# Column keys that are not valid GoogleSQL parameter names.
keyed = Table(
    "typed_keyed",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("my_col", String(10), key="my-col"),
    Column("other", String(10), key="a`b,c"),
    Column("note", String(10), key="1st note"),
    Index("where", "my-col"),  # a reserved word as an index name
)

pairs = Table(
    "typed_pairs",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("a_b", BigInteger),
)

numbers = Table(
    "typed_numbers",
    Base.metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("ratio", Float),
    Column("single", FLOAT32),
    Column("singles", ARRAY(FLOAT32)),
    Column("amount", Numeric),
    Column("amounts", ARRAY(Numeric)),
)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def database_path(spanner_database_factory):
    """One database for the module; tests insert rows under keys of their own."""
    path = await spanner_database_factory()
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    return path


@pytest_asyncio.fixture(params=["native", "threaded"])
async def engine(request: pytest.FixtureRequest, database_path) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(f"spanner+aiospanner:///{database_path}?backend={request.param}")
    yield engine
    await engine.dispose()


def doc_values(number: int) -> dict[str, Any]:
    return {
        "embedding": [1.0, 0.5, float(number)],
        "single": 1.5 + number,
        "singles": [0.25, float(number)],
        "doc": {"n": number, "tags": ["a", "b"]},
    }


async def read_docs(engine: AsyncEngine, batch: str) -> dict[uuid.UUID, dict[str, Any]]:
    async with engine.connect() as conn:
        rows = await conn.execute(select(TypedDoc.__table__).where(TypedDoc.batch == batch))
        return {row.id: {name: row._mapping[name] for name in doc_values(0)} for row in rows}


async def test_orm_add_all_with_python_side_key(engine: AsyncEngine) -> None:
    batch = uuid.uuid4().hex
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    docs = [TypedDoc(batch=batch, **doc_values(number)) for number in range(3)]
    async with sessions.begin() as session:
        session.add_all(docs)

    stored = await read_docs(engine, batch)
    assert stored == {doc.id: doc_values(number) for number, doc in enumerate(docs)}


async def test_core_insert_returning_several_rows(engine: AsyncEngine) -> None:
    batch = uuid.uuid4().hex
    rows = [{"id": uuid.uuid4(), "batch": batch, **doc_values(number)} for number in range(4)]
    table = TypedDoc.__table__
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(table).returning(table.c.id, table.c.doc, sort_by_parameter_order=True), rows
        )
        returned = result.all()

    assert [(row.id, row.doc) for row in returned] == [(row["id"], row["doc"]) for row in rows]
    stored = await read_docs(engine, batch)
    assert stored == {row["id"]: doc_values(number) for number, row in enumerate(rows)}


NUMBER_ROW = {
    "ratio": 2,  # int into FLOAT64
    "single": 3,  # int into FLOAT32
    "singles": [1, 2.5],  # ints into ARRAY<FLOAT32>
    "amount": 0.1,  # float into NUMERIC
    "amounts": [0.25, 1 / 3, 1e-7],  # floats into ARRAY<NUMERIC>, rounded to 9 places
}
STORED_NUMBER_ROW = {
    "ratio": 2.0,
    "single": 3.0,
    "singles": [1.0, 2.5],
    "amount": decimal.Decimal("0.1"),
    "amounts": [
        decimal.Decimal("0.25"),
        decimal.Decimal("0.333333333"),
        decimal.Decimal("0.0000001"),
    ],
}


@pytest.mark.parametrize("path", ["single", "executemany", "insertmanyvalues"])
async def test_numbers_of_the_other_kind_are_converted(engine: AsyncEngine, path: str) -> None:
    base = uuid.uuid4().int % 10**15 * 10
    count = 1 if path == "single" else 3
    rows = [{"id": base + number, **NUMBER_ROW} for number in range(count)]
    statement = insert(numbers)
    if path == "insertmanyvalues":
        statement = statement.returning(numbers.c.id, sort_by_parameter_order=True)
    async with engine.begin() as conn:
        result = await conn.execute(statement, rows[0] if path == "single" else rows)
        if path == "insertmanyvalues":
            assert result.scalars().all() == [row["id"] for row in rows]

    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                select(numbers).where(numbers.c.id >= base, numbers.c.id < base + count)
            )
        ).all()
    assert len(stored) == count
    for row in stored:
        values = {name: row._mapping[name] for name in STORED_NUMBER_ROW}
        assert values == STORED_NUMBER_ROW
        assert type(values["ratio"]) is float


async def test_labels_with_backticks_and_backslashes_round_trip(engine: AsyncEngine) -> None:
    names = ["a`b", "back\\slash", "both\\`end\\"]
    async with engine.connect() as conn:
        result = await conn.execute(
            select(*(literal(index).label(name) for index, name in enumerate(names)))
        )
        assert list(result.keys()) == names
        assert result.one() == (0, 1, 2)


async def test_spanner_rejects_table_names_with_a_backtick(engine: AsyncEngine) -> None:
    # Spanner DDL only accepts [A-Za-z][A-Za-z0-9_]* names, so the escaped name
    # is refused as a whole; nothing else in the statement runs.
    hostile = Table(
        "x` (id INT64) PRIMARY KEY (id)--",
        MetaData(),
        Column("id", Integer, primary_key=True, autoincrement=False),
    )
    with pytest.raises(exc.ProgrammingError, match="Error parsing Spanner DDL"):
        async with engine.begin() as conn:
            await conn.run_sync(hostile.create)

    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names())
    assert "x" not in tables


async def test_column_spelled_like_a_row_parameter_keeps_its_type(engine: AsyncEngine) -> None:
    base = uuid.uuid4().int % 10**15 * 10
    rows = [{"id": base + n, "a": f"row{n}", "a__1": {"n": n}} for n in range(3)]
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(lookalike).returning(lookalike.c.id, sort_by_parameter_order=True), rows
        )
        assert result.scalars().all() == [row["id"] for row in rows]

    async with engine.connect() as conn:
        stored = await conn.execute(
            select(lookalike.c.a, lookalike.c["a__1"])
            .where(lookalike.c.id >= base, lookalike.c.id < base + 3)
            .order_by(lookalike.c.id)
        )
        assert stored.all() == [(row["a"], row["a__1"]) for row in rows]


@pytest.mark.parametrize("count", [1, 3])
async def test_column_keys_that_need_escaping_round_trip(engine: AsyncEngine, count: int) -> None:
    base = uuid.uuid4().int % 10**15 * 10
    rows = [
        {"id": base + n, "my-col": f"m{n}", "a`b,c": f"o{n}", "1st note": f"n{n}"}
        for n in range(count)
    ]
    async with engine.begin() as conn:
        await conn.execute(insert(keyed).returning(keyed.c.id), rows)

    query = force_index(
        select(keyed.c["my-col"], keyed.c["a`b,c"], keyed.c["1st note"])
        .where(keyed.c["my-col"].in_([row["my-col"] for row in rows]))
        .where(keyed.c.id >= base, keyed.c.id < base + count)
        .order_by(keyed.c.id),
        keyed,
        "where",
    )
    async with engine.connect() as conn:
        stored = (await conn.execute(query)).all()
    assert stored == [(row["my-col"], row["a`b,c"], row["1st note"]) for row in rows]


async def test_parameter_named_like_a_row_parameter_is_refused(engine: AsyncEngine) -> None:
    # "a-b" escapes to "a_b", taken by the column "a_b"; SQLAlchemy renames it
    # "a_b__1", which in a two-row INSERT is row 1 of "a_b". Without the check
    # the RETURNING expression would add the row's value instead of 100.
    base = uuid.uuid4().int % 10**15 * 10
    statement = insert(pairs).returning(
        pairs.c.id,
        (pairs.c.a_b + bindparam("a-b", 100, type_=BigInteger)).label("z"),
        sort_by_parameter_order=True,
    )
    rows = [{"id": base, "a_b": 1}, {"id": base + 1, "a_b": 2}]
    with pytest.raises(exc.CompileError, match="sent as @a_b__1"):
        async with engine.begin() as conn:
            await conn.execute(statement, rows)

    async with engine.begin() as conn:  # one row at a time is still correct
        returned = [(await conn.execute(statement, row)).one() for row in rows]
    assert returned == [(base, 101), (base + 1, 102)]
