"""Read-write transactions on real Spanner: options, change streams, concurrency and limits."""

import asyncio
import contextlib
import datetime as dt
import json
import math
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio
from google.api_core import exceptions as gexc
from google.cloud.spanner_v1 import TypeCode, param_types
from google.protobuf.struct_pb2 import Struct, Value

from aiospanner import (
    BatchLimits,
    Database,
    DatabasePath,
    Mutation,
    NotSupportedError,
    ProgrammingError,
    ReadWriteTransaction,
    TransactionOptions,
)
from aiospanner.limits import MAX_MUTATIONS_PER_COMMIT

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]

Opener = Callable[..., AbstractAsyncContextManager[Database]]

OPTION_CASES = {
    "tags": TransactionOptions(transaction_tag="app=aiospanner,case=tags"),
    "priority-low": TransactionOptions(priority="low"),
    "priority-medium": TransactionOptions(priority="medium"),
    "priority-high": TransactionOptions(priority="high"),
    "max-commit-delay": TransactionOptions(max_commit_delay=dt.timedelta(milliseconds=100)),
    "repeatable-read": TransactionOptions(isolation_level="repeatable_read"),
}

BULK_COLUMNS = ["run", "id", "a", "b", "c"]

READ_CHANGES = """
SELECT ChangeRecord FROM READ_watched_changes(
    start_timestamp => @start,
    end_timestamp => @end,
    partition_token => @token,
    heartbeat_milliseconds => 10000
)
"""


@pytest_asyncio.fixture(scope="module", params=BACKENDS)
async def db(
    request: pytest.FixtureRequest, core_database_path: DatabasePath, open_cloud_database: Opener
) -> AsyncIterator[Database]:
    async with open_cloud_database(core_database_path, request.param) as database:
        yield database


def _names(*labels: str) -> list[str]:
    run = uuid.uuid4().hex[:16]
    return [f"{label}-{run}" for label in labels]


async def _insert_counter(txn: ReadWriteTransaction, name: str, tag: str | None = None) -> int:
    return await txn.execute_update(
        "INSERT INTO counters (name, value) VALUES (@name, 1)", {"name": name}, request_tag=tag
    )


@pytest.mark.parametrize("case", list(OPTION_CASES))
async def test_transaction_options_are_accepted(db: Database, case: str) -> None:
    options = OPTION_CASES[case]
    names = _names("begin", "run", "mutation")

    txn = await db.backend.begin(options)
    try:
        assert await _insert_counter(txn, names[0], tag=f"case={case}") == 1
        committed = await txn.commit()
    finally:
        await txn.rollback()
    assert committed.commit_timestamp is not None

    async def unit(txn: ReadWriteTransaction) -> int:
        return await _insert_counter(txn, names[1], tag=f"case={case}")

    assert await db.run_in_transaction(unit, options=options) == 1
    written = await db.insert("counters", ["name", "value"], [(names[2], 1)], options=options)
    assert written.commits == 1
    assert written.commit_timestamps[0] is not None

    stored = await db.execute(
        "SELECT name, value FROM counters WHERE name IN UNNEST(@names) ORDER BY name",
        {"names": names},
    )
    assert stored.rows == sorted((name, 1) for name in names)


def _raw_value(value: Value, type_pb: Any) -> Any:
    """Decode a raw protobuf ``Value`` of a result set, guided by its raw ``Type``."""
    if value.WhichOneof("kind") == "null_value":
        return None
    if type_pb.code == TypeCode.ARRAY:
        return [_raw_value(item, type_pb.array_element_type) for item in value.list_value.values]
    if type_pb.code == TypeCode.STRUCT:
        fields = type_pb.struct_type.fields
        items = value.list_value.values
        return {f.name: _raw_value(item, f.type_) for f, item in zip(fields, items, strict=True)}
    if type_pb.code == TypeCode.JSON:
        return json.loads(value.string_value)
    if type_pb.code == TypeCode.BOOL:
        return value.bool_value
    return value.string_value  # STRING, INT64 and TIMESTAMP travel as strings


def _rfc3339(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _close_channel(database: Any) -> None:
    """Close the gRPC channel a synchronous ``Database`` opened, if it opened one."""
    transport = getattr(getattr(database, "_spanner_api", None), "transport", None)
    if transport is not None:
        transport.close()


@contextlib.contextmanager
def _sync_database(path: DatabasePath) -> Iterator[Any]:
    """A synchronous client ``Database`` that releases its client resources on exit.

    The synchronous ``Client`` has no ``close`` for its gRPC channel, so the
    sessions manager and the channel are closed here.
    """
    from google.cloud.spanner_v1 import Client

    with contextlib.ExitStack() as cleanup:
        client = Client(project=path.project, disable_builtin_metrics=True)
        cleanup.callback(client.close)
        database = client.instance(path.instance).database(path.database)
        cleanup.callback(_close_channel, database)
        cleanup.callback(database.close)
        yield database


def _read_changed_keys(path: DatabasePath, start: dt.datetime, end: dt.datetime) -> set[str]:
    """Read every partition of ``watched_changes`` with the raw ``ExecuteStreamingSql`` RPC.

    This reader is independent of aiospanner on purpose: the client's snapshot
    cannot read change streams (see ``test_change_stream_query_through_execute``).
    """
    from google.cloud.spanner_v1 import ExecuteSqlRequest, TransactionSelector
    from google.cloud.spanner_v1 import TransactionOptions as PbTransactionOptions

    strong = TransactionSelector(
        single_use=PbTransactionOptions(read_only=PbTransactionOptions.ReadOnly(strong=True))
    )
    keys: set[str] = set()
    pending: list[tuple[str | None, str]] = [(None, _rfc3339(start))]
    seen: set[str] = set()
    with _sync_database(path) as database:
        session = database.session()
        session.create()
        try:
            while pending:
                token, since = pending.pop()
                params = Struct(
                    fields={
                        "start": Value(string_value=since),
                        "end": Value(string_value=_rfc3339(end)),
                        "token": (
                            Value(null_value=0) if token is None else Value(string_value=token)
                        ),
                    }
                )
                request = ExecuteSqlRequest(
                    session=session.name,
                    sql=READ_CHANGES,
                    params=params,
                    param_types={
                        "start": param_types.TIMESTAMP,
                        "end": param_types.TIMESTAMP,
                        "token": param_types.STRING,
                    },
                    transaction=strong,
                )
                row_type: Any = None
                stream = database.spanner_api.execute_streaming_sql(
                    request=request, metadata=[("google-cloud-resource-prefix", database.name)]
                )
                for item in stream:
                    partial = item._pb
                    assert not partial.chunked_value, "chunked values are not reassembled here"
                    if partial.HasField("metadata"):
                        row_type = partial.metadata.row_type.fields[0].type_
                    for records in partial.values:
                        for record in _raw_value(records, row_type):
                            for change in record["data_change_record"]:
                                keys.update(mod["keys"]["id"] for mod in change["mods"])
                            for children in record["child_partitions_record"]:
                                for child in children["child_partitions"]:
                                    if child["token"] not in seen:
                                        seen.add(child["token"])
                                        pending.append(
                                            (child["token"], children["start_timestamp"])
                                        )
        finally:
            session.delete()
    return keys


async def test_exclude_txn_from_change_streams(db: Database) -> None:
    excluded = TransactionOptions(exclude_txn_from_change_streams=True)
    names = _names(
        "first", "begin-in", "begin-out", "run-in", "run-out", "mutation-in", "mutation-out", "last"
    )
    first, begin_in, begin_out, run_in, run_out, mutation_in, mutation_out, last = names

    async def write(name: str, options: TransactionOptions | None, path: str) -> None:
        if path == "mutation":
            await db.insert("watched", ["id", "v"], [(name, 1)], options=options)
            return
        if path == "run":

            async def unit(txn: ReadWriteTransaction) -> int:
                return await txn.execute_update(
                    "INSERT INTO watched (id, v) VALUES (@id, 1)", {"id": name}
                )

            await db.run_in_transaction(unit, options=options)
            return
        async with db.transaction(options) as txn:
            await txn.execute_update("INSERT INTO watched (id, v) VALUES (@id, 1)", {"id": name})

    start = (
        await db.apply([Mutation.insert("watched", ["id", "v"], [(first, 1)])])
    ).commit_timestamp
    for path, included, left_out in (
        ("begin", begin_in, begin_out),
        ("run", run_in, run_out),
        ("mutation", mutation_in, mutation_out),
    ):
        await write(included, None, path)
        await write(left_out, excluded, path)
    end = (await db.apply([Mutation.insert("watched", ["id", "v"], [(last, 1)])])).commit_timestamp
    assert start is not None
    assert end is not None

    stored = await db.execute(
        "SELECT id FROM watched WHERE id IN UNNEST(@ids) ORDER BY id", {"ids": names}
    )
    assert stored.scalars() == sorted(names)  # every write committed

    changed = await asyncio.to_thread(
        _read_changed_keys,
        db.path,
        start - dt.timedelta(milliseconds=1),
        end + dt.timedelta(milliseconds=1),
    )
    assert {first, begin_in, run_in, mutation_in, last} <= changed
    assert {begin_out, run_out, mutation_out}.isdisjoint(changed)


UPSTREAM_BUG = (
    "this test pins googleapis/google-cloud-python#19127 (google-cloud-spanner cannot decode "
    "change stream results). Once it is fixed upstream, delete this test and "
    "aiospanner.backends._common.decoding_results; the failure is not an aiospanner regression"
)


async def _expect_change_stream_unsupported(run: Callable[[], Awaitable[object]]) -> None:
    caught: NotSupportedError | None = None
    try:
        await run()
    except NotSupportedError as error:
        caught = error
    assert caught is not None, f"the change stream query now succeeds: {UPSTREAM_BUG}"
    assert "change stream queries are not supported" in str(caught), UPSTREAM_BUG
    assert isinstance(caught.__cause__, OverflowError), UPSTREAM_BUG


async def test_change_stream_query_through_execute(db: Database) -> None:
    """A change stream query raises ``NotSupportedError`` instead of a raw ``OverflowError``.

    Pins googleapis/google-cloud-python#19127: Spanner answers a change stream
    query with an INT64-max read timestamp that google-cloud-spanner cannot
    convert to ``datetime``. Once that is fixed upstream, this test fails by
    design (the query succeeds); delete it and ``decoding_results`` then.
    """
    (name,) = _names("execute")
    committed = (
        await db.apply([Mutation.insert("watched", ["id", "v"], [(name, 1)])])
    ).commit_timestamp
    assert committed is not None
    params = {
        "start": committed - dt.timedelta(milliseconds=1),
        "end": committed + dt.timedelta(milliseconds=1),
        "token": None,
    }
    types = {"token": param_types.STRING}

    async def drain() -> None:
        async for _row in db.stream(READ_CHANGES, params, param_types=types):
            pass

    await _expect_change_stream_unsupported(
        lambda: db.execute(READ_CHANGES, params, param_types=types)
    )
    await _expect_change_stream_unsupported(drain)


async def test_max_commit_delay_above_limit_is_rejected(db: Database) -> None:
    options = TransactionOptions(max_commit_delay=dt.timedelta(milliseconds=600))
    mutation_name, txn_name = _names("mutation", "txn")

    with pytest.raises(ProgrammingError) as mutation_error:
        await db.apply(
            [Mutation.insert("counters", ["name", "value"], [(mutation_name, 1)])], options=options
        )
    assert isinstance(mutation_error.value.__cause__, gexc.InvalidArgument)

    with pytest.raises(ProgrammingError) as txn_error:
        async with db.transaction(options) as txn:
            await _insert_counter(txn, txn_name)
    assert isinstance(txn_error.value.__cause__, gexc.InvalidArgument)

    stored = await db.execute(
        "SELECT COUNT(*) FROM counters WHERE name IN UNNEST(@names)",
        {"names": [mutation_name, txn_name]},
    )
    assert stored.scalar() == 0


async def test_concurrent_increments_end_with_exact_count(db: Database) -> None:
    (name,) = _names("hits")
    await db.insert("counters", ["name", "value"], [(name, 0)])

    async def increment(txn: ReadWriteTransaction) -> int:
        current = (
            await txn.execute_sql("SELECT value FROM counters WHERE name = @name", {"name": name})
        ).scalar()
        await asyncio.sleep(0.05)
        return await txn.execute_update(
            "UPDATE counters SET value = @value WHERE name = @name",
            {"value": current + 1, "name": name},
        )

    results = await asyncio.gather(*(db.run_in_transaction(increment) for _ in range(10)))
    assert results == [1] * 10
    final = await db.execute("SELECT value FROM counters WHERE name = @name", {"name": name})
    assert final.scalar() == 10


async def test_write_over_mutation_limit_splits_commits(db: Database) -> None:
    run = uuid.uuid4().hex
    rows = [(run, i, i, i * 2, "x") for i in range(20_000)]
    assert len(rows) * len(BULK_COLUMNS) > MAX_MUTATIONS_PER_COMMIT
    rows_per_commit = BatchLimits().max_mutations // len(BULK_COLUMNS)

    result = await db.insert("bulk", BULK_COLUMNS, rows, concurrency=2)

    assert result.rows == len(rows)
    assert result.commits == math.ceil(len(rows) / rows_per_commit)
    assert result.commits > 1
    assert all(ts is not None for ts in result.commit_timestamps)
    count = await db.execute("SELECT COUNT(*) FROM bulk WHERE run = @run", {"run": run})
    assert count.scalar() == len(rows)


async def test_single_commit_over_mutation_limit_fails(db: Database) -> None:
    run = uuid.uuid4().hex
    rows = [(run, i, i, i, "x") for i in range(16_500)]
    mutation = Mutation.insert("bulk", BULK_COLUMNS, rows)
    assert mutation.mutation_count > MAX_MUTATIONS_PER_COMMIT

    with pytest.raises(ProgrammingError, match=r"(?i)mutations") as in_transaction:
        async with db.transaction() as txn:
            txn.buffer([mutation])
    assert isinstance(in_transaction.value.__cause__, gexc.InvalidArgument)

    with pytest.raises(ProgrammingError, match=r"(?i)mutations") as applied:
        await db.apply([mutation])
    assert isinstance(applied.value.__cause__, gexc.InvalidArgument)

    count = await db.execute("SELECT COUNT(*) FROM bulk WHERE run = @run", {"run": run})
    assert count.scalar() == 0
