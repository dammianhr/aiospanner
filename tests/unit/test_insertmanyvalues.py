"""Tripwire for the insertmanyvalues parameter naming the dialect works around.

SQLAlchemy 2.1 names the input sizes of a multi-row INSERT batch differently
from the parameters it executes (``key_0`` against ``key__0``). The dialect
re-keys them; these tests run real batches through the dialect against a
recording backend, without the emulator, so a SQLAlchemy upgrade that changes
either name fails here first.
"""

import uuid

import pytest
from google.cloud.spanner_v1 import TypeCode, param_types
from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Float,
    MetaData,
    Numeric,
    String,
    Table,
    bindparam,
    exc,
    insert,
)
from sqlalchemy.engine import default
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import NullPool
from sqlalchemy.sql.compiler import _InsertManyValuesBatch

from aiospanner import Column as ResultColumn
from aiospanner import ResultSet
from aiospanner.sqlalchemy import ARRAY, FLOAT32, Vector
from aiospanner.sqlalchemy.dialect import SpannerDialect

URL = "spanner+aiospanner:///projects/p/instances/i/databases/d"

metadata = MetaData()
typed = Table(
    "typed",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("embedding", Vector(3)),
    Column("single", FLOAT32),
    Column("singles", ARRAY(FLOAT32)),
    Column("doc", JSON),
    Column("ratio", Float),
    Column("amount", Numeric),
    Column("note", String(10)),
)

EXPECTED_CODES = {
    "id": TypeCode.INT64,
    "embedding": TypeCode.ARRAY,
    "single": TypeCode.FLOAT32,
    "singles": TypeCode.ARRAY,
    "doc": TypeCode.JSON,
    "ratio": TypeCode.FLOAT64,
    "amount": TypeCode.NUMERIC,
    "note": TypeCode.STRING,
}


lookalike = Table(
    "lookalike",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("a", String(10)),
    Column("a__1", JSON),
)


pairs = Table(
    "pairs",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("a_b", BigInteger),
    Column("my_col", String(10)),
    Column("other", String(10), key="my-col"),
)


class Base(DeclarativeBase):
    pass


class Doc(Base):
    __tablename__ = "docs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    embedding: Mapped[list[float]] = mapped_column(Vector(3))


class RecordingTransaction:
    """Records each statement with its parameters and declared types."""

    has_writes = False
    transaction_id = None

    def __init__(self) -> None:
        self.statements: list[tuple[str, dict, dict]] = []
        self.tags: list[str | None] = []

    def _record(self, sql, params, param_types, request_tag=None) -> None:
        self.statements.append((sql, dict(params or {}), dict(param_types or {})))
        self.tags.append(request_tag)

    async def execute_sql(self, sql, params=None, param_types=None, *, request_tag=None):
        self._record(sql, params, param_types, request_tag)
        # THEN RETURN gives the key of each row, once per returned column
        # (SQLAlchemy adds the key again as the sentinel that orders rows).
        returned = sql.partition("THEN RETURN")[2].split(",")
        params = params or {}
        keys = sorted(
            (name for name in params if name.rpartition("__")[0] == "id"),
            key=lambda name: int(name.rpartition("__")[2]),
        )
        rows = [(params[name],) * len(returned) for name in keys or ["id"]]
        columns = [ResultColumn(f"c{index}", None) for index in range(len(returned))]
        return ResultSet(columns=columns, rows=rows, row_count=len(rows))

    async def execute_update(self, sql, params=None, param_types=None, *, request_tag=None):
        self._record(sql, params, param_types, request_tag)
        return 1

    async def batch_update(self, statements) -> list[int]:
        for statement in statements:
            self._record(statement.sql, statement.params, statement.param_types)
        return [1] * len(statements)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class RecordingBackend:
    # What information_schema.database_options reports at connect time.
    database_dialect = "GOOGLE_STANDARD_SQL"

    def __init__(self) -> None:
        self.txn = RecordingTransaction()

    async def execute_query(self, sql, params=None, param_types=None, options=None):
        # The dialect checks the database dialect on its first connection.
        return ResultSet(
            columns=[ResultColumn("option_value", None)],
            rows=[(self.database_dialect,)],
            row_count=1,
        )

    async def begin(self, options=None, *, retry_of=None) -> RecordingTransaction:
        return self.txn

    async def run_in_transaction(self, fn, options=None, *, timeout=None):
        return await fn(self.txn)


@pytest.fixture
def backend() -> RecordingBackend:
    return RecordingBackend()


@pytest.fixture
async def engine(backend: RecordingBackend):
    engine = create_async_engine(URL, connect_args={"backend": backend}, poolclass=NullPool)
    yield engine
    await engine.dispose()


def row(number: int) -> dict:
    return {
        "id": number,
        "embedding": [1.0, 0.0, 0.0],
        "single": 1.5,
        "singles": [1.0, 2.0],
        "doc": {"n": number},
        "ratio": 2,
        "amount": 0.25,
        "note": "x",
    }


def assert_every_parameter_is_declared(statements: list[tuple[str, dict, dict]]) -> None:
    assert statements
    for sql, params, declared in statements:
        # Every declared name must be a parameter the statement executes with,
        # and every parameter must have its declared type.
        assert set(declared) == set(params), sql


async def test_multi_row_insert_returning_declares_every_parameter(
    engine: AsyncEngine, backend: RecordingBackend
) -> None:
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(typed).returning(typed.c.id, sort_by_parameter_order=True),
            [row(1), row(2), row(3)],
        )
        assert result.scalars().all() == [1, 2, 3]

    statements = backend.txn.statements
    assert len(statements) == 1  # one batch: insertmanyvalues, not one INSERT per row
    assert_every_parameter_is_declared(statements)
    _, params, declared = statements[0]
    assert set(params) == {f"{key}__{index}" for key in EXPECTED_CODES for index in range(3)}
    for name, spanner_type in declared.items():
        assert spanner_type.code == EXPECTED_CODES[name.rpartition("__")[0]], name
    assert declared["embedding__0"].array_element_type.code == TypeCode.FLOAT32
    assert declared["singles__2"].array_element_type.code == TypeCode.FLOAT32


async def test_batches_split_by_page_size_each_declare_their_parameters(
    engine: AsyncEngine, backend: RecordingBackend
) -> None:
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(typed).returning(typed.c.id, sort_by_parameter_order=True),
            [row(number) for number in range(5)],
            execution_options={"insertmanyvalues_page_size": 2},
        )
        # The rows of every batch come back, in order: the dialect yields each
        # batch before the next one is built, so its RETURNING rows are read.
        assert result.scalars().all() == [0, 1, 2, 3, 4]

    statements = backend.txn.statements
    assert len(statements) == 3
    assert_every_parameter_is_declared(statements)


async def test_request_tag_reaches_every_batch(
    engine: AsyncEngine, backend: RecordingBackend
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            insert(typed).returning(typed.c.id, sort_by_parameter_order=True),
            [row(number) for number in range(5)],
            execution_options={"insertmanyvalues_page_size": 2, "request_tag": "bulk"},
        )
        await conn.execute(insert(typed), row(9))  # a later statement has no tag

    assert backend.txn.tags == ["bulk", "bulk", "bulk", None]


async def test_orm_add_all_with_python_side_key_declares_every_parameter(
    engine: AsyncEngine, backend: RecordingBackend
) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        session.add_all([Doc(embedding=[1.0, 0.0, 0.0]), Doc(embedding=[0.0, 1.0, 0.0])])

    inserts = [entry for entry in backend.txn.statements if entry[0].startswith("INSERT")]
    assert len(inserts) == 1
    assert_every_parameter_is_declared(inserts)
    _, _, declared = inserts[0]
    assert declared["embedding__1"].array_element_type.code == TypeCode.FLOAT32
    assert declared["id__1"].code == TypeCode.UUID


async def test_row_names_win_over_a_column_spelled_like_one(
    engine: AsyncEngine, backend: RecordingBackend
) -> None:
    # Row 1 of column "a" and column "a__1" share the name "a__1"; SQLAlchemy
    # gives it to the row and renames the column's rows to "a__1__<row>".
    async with engine.begin() as conn:
        await conn.execute(
            insert(lookalike).returning(lookalike.c.id),
            [{"id": 1, "a": "x", "a__1": {"n": 1}}, {"id": 2, "a": "y", "a__1": {"n": 2}}],
        )

    [(_, params, declared)] = backend.txn.statements
    assert_every_parameter_is_declared(backend.txn.statements)
    assert params["a__1"] == "y"
    assert declared["a__1"].code == TypeCode.STRING
    assert declared["a__1__0"].code == TypeCode.JSON
    assert declared["a__1__1"].code == TypeCode.JSON


async def test_single_row_insert_keeps_its_parameter_names(
    engine: AsyncEngine, backend: RecordingBackend
) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(typed).returning(typed.c.id), [row(1)])

    assert_every_parameter_is_declared(backend.txn.statements)
    _, params, _ = backend.txn.statements[0]
    assert set(params) == set(EXPECTED_CODES)


def imv_batch(
    parameters: dict, *, size: int = 2, processed_setinputsizes=None, rows=None
) -> _InsertManyValuesBatch:
    return _InsertManyValuesBatch(
        replaced_statement="INSERT",
        replaced_parameters=parameters,
        processed_setinputsizes=processed_setinputsizes,
        batch=rows if rows is not None else [],
        sentinel_values=[],
        current_batch_size=size,
        batchnum=1,
        total_batches=1,
        rows_sorted=False,
        is_downgraded=False,
    )


def deliver(monkeypatch: pytest.MonkeyPatch, batch, generic_setinputsizes) -> list:
    monkeypatch.setattr(
        default.DefaultDialect,
        "_deliver_insertmanyvalues_batches",
        lambda self, *args: iter([batch]),
    )
    return list(
        SpannerDialect()._deliver_insertmanyvalues_batches(
            None, None, "INSERT", [], generic_setinputsizes, None
        )
    )


def test_batches_without_input_sizes_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    batch = imv_batch({"a__0": 1})
    assert deliver(monkeypatch, batch, None) == [batch]


def test_only_declared_names_get_input_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    int64, string = param_types.INT64, param_types.STRING
    declared = [("a", int64, BigInteger()), ("where__x", string, String())]
    batch = imv_batch({"a__0": 1, "a__1": 2, "untyped__0": 3, "where__x": "kept as is"})

    [delivered] = deliver(monkeypatch, batch, declared)

    assert [(name, dbtype) for name, dbtype, _ in delivered.processed_setinputsizes] == [
        ("a__0", int64),
        ("a__1", int64),
        ("where__x", string),
    ]


def test_rows_beyond_the_batch_size_are_not_row_names(monkeypatch: pytest.MonkeyPatch) -> None:
    # In a one-row batch "a__1" cannot be row 1 of "a": it is the column "a__1".
    string, json_type = param_types.STRING, param_types.JSON
    declared = [("a", string, String()), ("a__1", json_type, JSON())]
    batch = imv_batch({"a__0": "x", "a__1__0": {"n": 1}}, size=1)

    [delivered] = deliver(monkeypatch, batch, declared)

    assert [(name, dbtype) for name, dbtype, _ in delivered.processed_setinputsizes] == [
        ("a__0", string),
        ("a__1__0", json_type),
    ]


def test_row_at_a_time_batches_keep_the_statement_input_sizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # SQLAlchemy sends some statements one row at a time with the statement's
    # own parameter names and input sizes; they must not be re-keyed.
    declared = [("a", param_types.STRING, String()), ("a__1", param_types.JSON, JSON())]
    parameters = {"a": "x", "a__1": {"n": 1}}
    batch = imv_batch(parameters, size=1, processed_setinputsizes=declared, rows=[parameters])

    [delivered] = deliver(monkeypatch, batch, declared)

    assert delivered is batch


def returning_plus(name: str):
    """A multi-row INSERT whose RETURNING holds a bound parameter called ``name``."""
    return insert(pairs).returning(
        pairs.c.id,
        (pairs.c.a_b + bindparam(name, 100, type_=BigInteger)).label("z"),
        sort_by_parameter_order=True,
    )


@pytest.mark.parametrize("name", ["a-b", "a.b", "a_b__1"])
async def test_parameter_named_like_a_row_parameter_is_refused(
    engine: AsyncEngine, backend: RecordingBackend, name: str
) -> None:
    # "a-b" and "a.b" escape to "a_b", taken by the column, so SQLAlchemy
    # renames them "a_b__1": the name of row 1 of "a_b". Its value would be
    # silently replaced by the row's.
    with pytest.raises(exc.CompileError, match=r"sent as @a_b__1, the name of row 1"):
        async with engine.begin() as conn:
            await conn.execute(returning_plus(name), [{"id": 1, "a_b": 1}, {"id": 2, "a_b": 2}])
    assert backend.txn.statements == []


@pytest.mark.parametrize(
    ("name", "rows"),
    [
        ("a-b", 1),  # one row: no insertmanyvalues, no row names
        ("a_b__5", 3),  # beyond the rows of any batch
        ("limit", 3),  # unrelated to any VALUES key
    ],
)
async def test_parameters_that_cannot_collide_are_accepted(
    engine: AsyncEngine, backend: RecordingBackend, name: str, rows: int
) -> None:
    params = [{"id": n, "a_b": n} for n in range(rows)]
    async with engine.begin() as conn:
        await conn.execute(returning_plus(name), params[0] if rows == 1 else params)
    assert len(backend.txn.statements) == 1


async def test_escaped_keys_alike_in_values_are_accepted(
    engine: AsyncEngine, backend: RecordingBackend
) -> None:
    # "my-col" escapes to my_col__1 next to the column my_col; both are VALUES
    # keys, so their rows are my_col__<i> and my_col__1__<i>, not a collision.
    rows = [{"id": n, "a_b": n, "my_col": f"m{n}", "my-col": f"o{n}"} for n in range(3)]
    async with engine.begin() as conn:
        await conn.execute(insert(pairs).returning(pairs.c.id), rows)

    [(_, params, _)] = backend.txn.statements
    assert_every_parameter_is_declared(backend.txn.statements)
    assert params["my_col__1"] == "m1"
    assert params["my_col__1__1"] == "o1"


def test_statements_send_fewer_parameters_than_spanner_allows() -> None:
    # 10,000 parameters fit in a query, but the 10 MiB request cap does not
    # fit 1,000 rows of large vectors; see the comment in the dialect.
    assert SpannerDialect.insertmanyvalues_max_parameters == 950
