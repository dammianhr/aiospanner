import asyncio
import datetime as dt

import pytest

from aiospanner import (
    BatchLimits,
    CommitResult,
    Database,
    IntegrityError,
    Mutation,
    TransactionAbortedError,
)

ONE_ROW_PER_COMMIT = BatchLimits(max_rows=1)
ROWS = [(1,), (2,), (3,), (4,)]


class FakeBackend:
    """Commits mutations in memory and fails the ones holding a chosen value."""

    def __init__(self, fail_on: set[int] | None = None, delay: float = 0.0) -> None:
        self.fail_on = fail_on or set()
        self.error: type[Exception] = IntegrityError
        self.delay = delay
        self.attempted: list[int] = []
        self.committed: list[int] = []

    async def commit_mutations(self, mutations: list[Mutation], options=None) -> CommitResult:
        (mutation,) = mutations
        value = (mutation.values or mutation.keys)[0][0]
        self.attempted.append(value)
        await asyncio.sleep(self.delay)
        if value in self.fail_on:
            raise self.error(f"row {value} already exists")
        self.committed.append(value)
        return CommitResult(commit_timestamp=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))


async def test_write_reports_every_commit() -> None:
    backend = FakeBackend()
    result = await Database(backend).insert("t", ["id"], ROWS, limits=ONE_ROW_PER_COMMIT)
    assert (result.rows, result.commits) == (4, 4)
    assert len(result.commit_timestamps) == 4
    assert backend.committed == [1, 2, 3, 4]


async def test_failed_commit_stops_the_write_and_reports_what_was_applied() -> None:
    backend = FakeBackend(fail_on={3})
    with pytest.raises(IntegrityError) as raised:
        await Database(backend).insert("t", ["id"], ROWS, limits=ONE_ROW_PER_COMMIT)

    partial = raised.value.partial_result
    assert partial is not None
    assert (partial.rows, partial.commits) == (2, 2)
    assert backend.attempted == [1, 2, 3]  # the fourth commit never started
    assert raised.value.__notes__ == ["2 of 4 commits (2 rows) were applied before this error"]


async def test_concurrent_commits_in_flight_finish_and_are_counted() -> None:
    backend = FakeBackend(fail_on={1}, delay=0.01)
    with pytest.raises(IntegrityError) as raised:
        await Database(backend).insert("t", ["id"], ROWS, limits=ONE_ROW_PER_COMMIT, concurrency=2)

    partial = raised.value.partial_result
    assert partial is not None
    # Row 2 was in flight with row 1 and is not cancelled; rows 3 and 4 never start.
    assert backend.committed == [2]
    assert (partial.rows, partial.commits) == (1, 1)
    assert sorted(backend.attempted) == [1, 2]


async def test_delete_reports_partial_results_too() -> None:
    backend = FakeBackend(fail_on={2})
    with pytest.raises(IntegrityError) as raised:
        await Database(backend).delete("t", ROWS, limits=ONE_ROW_PER_COMMIT)
    assert raised.value.partial_result.rows == 1


async def test_single_commit_failure_has_no_partial_result() -> None:
    backend = FakeBackend(fail_on={1})
    with pytest.raises(IntegrityError) as raised:
        await Database(backend).insert("t", ["id"], ROWS)
    assert raised.value.partial_result is None
    assert not hasattr(raised.value, "__notes__")


async def test_earliest_failed_batch_is_raised_when_several_fail() -> None:
    backend = FakeBackend(fail_on={1, 2}, delay=0.01)
    with pytest.raises(IntegrityError, match="row 1 already exists") as raised:
        await Database(backend).insert("t", ["id"], ROWS, limits=ONE_ROW_PER_COMMIT, concurrency=2)
    assert raised.value.partial_result.commits == 0
    assert backend.committed == []


async def test_error_of_another_type_gets_the_note_only() -> None:
    backend = FakeBackend(fail_on={2})
    backend.error = ValueError  # what the client raises for a value it cannot send
    with pytest.raises(ValueError, match="row 2") as raised:
        await Database(backend).insert("t", ["id"], ROWS, limits=ONE_ROW_PER_COMMIT)
    assert raised.value.__notes__ == ["1 of 4 commits (1 rows) were applied before this error"]
    assert not hasattr(raised.value, "partial_result")


async def test_cancelling_the_write_reports_nothing() -> None:
    backend = FakeBackend(delay=0.05)
    task = asyncio.ensure_future(
        Database(backend).insert("t", ["id"], ROWS, limits=ONE_ROW_PER_COMMIT)
    )
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as raised:
        await task
    assert not hasattr(raised.value, "__notes__")
    assert backend.committed == []  # the commit in flight was cancelled, outcome unknown


async def test_backend_result_only_needs_a_commit_timestamp() -> None:
    class Stamp:
        commit_timestamp = None

    class DuckBackend:
        async def commit_mutations(self, mutations, options=None):
            return Stamp()

    result = await Database(DuckBackend()).insert("t", ["id"], ROWS, limits=ONE_ROW_PER_COMMIT)
    assert (result.rows, result.commits) == (4, 4)


class AbortingTransaction:
    transaction_id = b"aborted-id"

    def __init__(self) -> None:
        self.rolled_back = False

    async def commit(self) -> None:
        raise TransactionAbortedError("conflict")

    async def rollback(self) -> None:
        self.rolled_back = True


class BeginRecorder:
    def __init__(self) -> None:
        self.retry_of: list[bytes | None] = []
        self.txn = AbortingTransaction()

    async def begin(self, options=None, *, retry_of=None) -> AbortingTransaction:
        self.retry_of.append(retry_of)
        return self.txn


async def test_transaction_abort_carries_the_id_for_a_hand_written_retry() -> None:
    backend = BeginRecorder()
    db = Database(backend)
    with pytest.raises(TransactionAbortedError) as raised:
        async with db.transaction():
            pass
    assert raised.value.transaction_id == b"aborted-id"
    assert backend.txn.rolled_back

    with pytest.raises(TransactionAbortedError):
        async with db.transaction(retry_of=raised.value.transaction_id):
            pass
    assert backend.retry_of == [None, b"aborted-id"]
