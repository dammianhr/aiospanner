"""The backend protocol: the only layer that talks to ``google-cloud-spanner``.

Everything above this module (the data API, the DB-API and the SQLAlchemy
dialect) works with the types defined here, so a backend can be swapped without
touching them. Two implementations ship with aiospanner:
:class:`~aiospanner.backends.native.NativeBackend` and
:class:`~aiospanner.backends.threaded.ThreadedBackend`.
"""

from __future__ import annotations

import datetime as dt
import math
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, TypeVar

from google.cloud.spanner_v1.types import Type

from aiospanner.config import DatabaseConfig

__all__ = [
    "DEFAULT_TRANSACTION_TIMEOUT",
    "Backend",
    "BatchWriteResult",
    "Column",
    "CommitResult",
    "Mutation",
    "MutationKind",
    "Priority",
    "ReadOnlyTransaction",
    "ReadOptions",
    "ReadWriteTransaction",
    "ResultSet",
    "Statement",
    "TransactionFn",
    "TransactionOptions",
]

T = TypeVar("T")

DEFAULT_TRANSACTION_TIMEOUT = 120.0
"""Seconds a retried read-write transaction may run before the last abort is raised."""

Priority = Literal["low", "medium", "high"]
MutationKind = Literal["insert", "update", "insert_or_update", "replace", "delete"]


@dataclass(frozen=True, slots=True)
class Column:
    """A result column.

    Attributes:
        name: Column name as returned by Spanner (empty for unnamed expressions).
        type: Spanner type from the result set metadata.
    """

    name: str
    type: Type | None


@dataclass(slots=True)
class ResultSet:
    """A fully materialized query or DML result.

    Attributes:
        columns: Result columns, in order. Empty for DML without ``THEN RETURN``.
        rows: Rows as tuples of plain Python values.
        row_count: Rows modified by a DML statement, or ``None`` for queries.
    """

    columns: list[Column] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    row_count: int | None = None

    def __len__(self) -> int:
        return len(self.rows)

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        return iter(self.rows)

    @property
    def keys(self) -> list[str]:
        """Column names, in order."""
        return [column.name for column in self.columns]

    def mappings(self) -> list[dict[str, Any]]:
        """Return the rows as dictionaries keyed by column name."""
        names = self.keys
        return [dict(zip(names, row, strict=True)) for row in self.rows]

    def scalars(self) -> list[Any]:
        """Return the first column of every row."""
        return [row[0] for row in self.rows]

    def scalar(self) -> Any:
        """Return the first column of the first row, or ``None`` when there are no rows."""
        return self.rows[0][0] if self.rows else None


@dataclass(frozen=True, slots=True)
class Statement:
    """A SQL statement with its parameters, for batch DML.

    Attributes:
        sql: The statement, with ``@name`` parameters (``$1`` on a PostgreSQL-dialect
            database, with the values under ``p1``).
        params: Parameter values by name.
        param_types: Parameter types by name; missing ones are inferred.
    """

    sql: str
    params: Mapping[str, Any] | None = None
    param_types: Mapping[str, Type] | None = None


@dataclass(frozen=True, slots=True)
class ReadOptions:
    """Options for reads outside read-write transactions.

    At most one staleness option may be set. Without any, reads are strong.

    Attributes:
        exact_staleness: Read at exactly this long ago.
        max_staleness: Read at a timestamp no older than this; single-use reads only.
        read_timestamp: Read at exactly this timestamp.
        min_read_timestamp: Read at a timestamp no older than this; single-use reads only.
        request_tag: Tag attached to the request for query statistics.
        priority: Request priority.
        timeout: Deadline, in seconds, of each request a query sends; a
            missed one fails with ``OperationalError``. A streamed query's
            deadline also runs while rows are processed, and client retries of
            transient errors get a fresh deadline. ``None`` keeps the client's
            defaults (one hour for a streamed query).

    Raises:
        ValueError: If more than one staleness option is set, or ``timeout`` is
            not positive and finite.
    """

    exact_staleness: dt.timedelta | None = None
    max_staleness: dt.timedelta | None = None
    read_timestamp: dt.datetime | None = None
    min_read_timestamp: dt.datetime | None = None
    request_tag: str | None = None
    priority: Priority | None = None
    timeout: float | None = None

    def __post_init__(self) -> None:
        _check_timeout(self.timeout)
        set_options = [
            name
            for name in ("exact_staleness", "max_staleness", "read_timestamp", "min_read_timestamp")
            if getattr(self, name) is not None
        ]
        if len(set_options) > 1:
            raise ValueError(f"only one staleness option may be set, got {', '.join(set_options)}")

    @property
    def is_bounded(self) -> bool:
        """Whether the options use bounded staleness, valid only for single-use reads."""
        return self.max_staleness is not None or self.min_read_timestamp is not None

    def snapshot_kwargs(self) -> dict[str, Any]:
        """Return the staleness keyword arguments for ``Database.snapshot()``."""
        kwargs: dict[str, Any] = {}
        for name in ("exact_staleness", "max_staleness", "read_timestamp", "min_read_timestamp"):
            value = getattr(self, name)
            if value is not None:
                kwargs[name] = value
        return kwargs


@dataclass(frozen=True, slots=True)
class TransactionOptions:
    """Options for read-write transactions and mutation commits.

    Attributes:
        transaction_tag: Tag attached to the transaction for lock statistics.
        priority: Commit and request priority.
        max_commit_delay: Latency the commit may trade for throughput (0 to 500 ms).
        exclude_txn_from_change_streams: Exclude the writes from change streams
            that allow it.
        isolation_level: ``"serializable"`` (Spanner's default) or ``"repeatable_read"``.
        timeout: Deadline, in seconds, of each request a statement of a
            read-write transaction sends; a missed one fails with
            ``OperationalError``. Client retries of transient errors get a
            fresh deadline. Commits, rollbacks and mutation writes keep the
            client's own deadlines. ``None`` keeps the client's defaults (30
            seconds for DML, one hour for a streamed query). Not to be
            confused with ``run_in_transaction(timeout=...)``, which bounds
            the retries of the whole unit.

    Raises:
        ValueError: If ``timeout`` is not positive and finite.
    """

    transaction_tag: str | None = None
    priority: Priority | None = None
    max_commit_delay: dt.timedelta | None = None
    exclude_txn_from_change_streams: bool = False
    isolation_level: Literal["serializable", "repeatable_read"] | None = None
    timeout: float | None = None

    def __post_init__(self) -> None:
        _check_timeout(self.timeout)


def _check_timeout(timeout: float | None) -> None:
    if timeout is None:
        return
    if isinstance(timeout, bool) or not 0 < timeout < math.inf:
        raise ValueError(f"timeout must be positive and finite, got {timeout!r}")


@dataclass(frozen=True, slots=True)
class Mutation:
    """A write applied at commit time, without reading first.

    Build instances with the class methods rather than the constructor.

    Attributes:
        kind: ``insert``, ``update``, ``insert_or_update``, ``replace`` or ``delete``.
        table: Table name.
        columns: Column names, for every kind except ``delete``.
        values: Rows of column values, for every kind except ``delete``.
        keys: Primary keys to delete, each a sequence of key column values.
        all_keys: For ``delete``, delete every row of the table.
        column_types: Spanner types of some or all columns, by name as written
            in ``columns`` (the match is exact). A value is
            converted to the form its type expects, as for query parameters: an
            ``int`` for a ``FLOAT64`` column is sent as a float, and a ``float``
            for a ``NUMERIC`` column as a ``Decimal``. Spanner rejects both
            without a declared type.
    """

    kind: MutationKind
    table: str
    columns: tuple[str, ...] = ()
    values: Sequence[Sequence[Any]] = ()
    keys: Sequence[Sequence[Any]] = ()
    all_keys: bool = False
    column_types: Mapping[str, Type] | None = field(default=None, hash=False)

    def __post_init__(self) -> None:
        width = len(self.columns)
        for index, row in enumerate(self.values):
            if len(row) != width:
                raise ValueError(f"row {index} has {len(row)} values for {width} columns")
        if self.column_types is not None:
            unknown = set(self.column_types) - set(self.columns)
            if unknown:
                raise ValueError(f"column_types names columns not written: {sorted(unknown)}")
            # A read-only copy: the caller's dict cannot change after validation.
            object.__setattr__(self, "column_types", MappingProxyType(dict(self.column_types)))

    @classmethod
    def insert(
        cls,
        table: str,
        columns: Sequence[str],
        values: Sequence[Sequence[Any]],
        *,
        column_types: Mapping[str, Type] | None = None,
    ) -> Mutation:
        """Insert rows; fails if a row already exists.

        Args:
            table: Table name.
            columns: Column names, in the order of each row's values.
            values: One sequence of values per row.
            column_types: Spanner types of some or all columns, by name.

        Returns:
            The mutation.

        Raises:
            ValueError: If a row does not have one value per column, or
                ``column_types`` names a column not in ``columns``.
        """
        return cls("insert", table, tuple(columns), values, column_types=column_types)

    @classmethod
    def update(
        cls,
        table: str,
        columns: Sequence[str],
        values: Sequence[Sequence[Any]],
        *,
        column_types: Mapping[str, Type] | None = None,
    ) -> Mutation:
        """Update existing rows; fails if a row does not exist.

        Args:
            table: Table name.
            columns: Column names, in the order of each row's values.
            values: One sequence of values per row.
            column_types: Spanner types of some or all columns, by name.

        Returns:
            The mutation.

        Raises:
            ValueError: If a row does not have one value per column, or
                ``column_types`` names a column not in ``columns``.
        """
        return cls("update", table, tuple(columns), values, column_types=column_types)

    @classmethod
    def insert_or_update(
        cls,
        table: str,
        columns: Sequence[str],
        values: Sequence[Sequence[Any]],
        *,
        column_types: Mapping[str, Type] | None = None,
    ) -> Mutation:
        """Insert rows or update the given columns of existing ones.

        Args:
            table: Table name.
            columns: Column names, in the order of each row's values.
            values: One sequence of values per row.
            column_types: Spanner types of some or all columns, by name.

        Returns:
            The mutation.

        Raises:
            ValueError: If a row does not have one value per column, or
                ``column_types`` names a column not in ``columns``.
        """
        return cls("insert_or_update", table, tuple(columns), values, column_types=column_types)

    @classmethod
    def replace(
        cls,
        table: str,
        columns: Sequence[str],
        values: Sequence[Sequence[Any]],
        *,
        column_types: Mapping[str, Type] | None = None,
    ) -> Mutation:
        """Insert rows, or delete and re-insert existing ones (unset columns become NULL).

        Args:
            table: Table name.
            columns: Column names, in the order of each row's values.
            values: One sequence of values per row.
            column_types: Spanner types of some or all columns, by name.

        Returns:
            The mutation.

        Raises:
            ValueError: If a row does not have one value per column, or
                ``column_types`` names a column not in ``columns``.
        """
        return cls("replace", table, tuple(columns), values, column_types=column_types)

    @classmethod
    def delete(
        cls, table: str, keys: Sequence[Sequence[Any]] = (), *, all_keys: bool = False
    ) -> Mutation:
        """Delete rows by primary key, or every row with ``all_keys=True``.

        Args:
            table: Table name.
            keys: Primary keys, each a sequence of key column values.
            all_keys: Delete every row of the table.

        Returns:
            The mutation.

        Raises:
            ValueError: If ``keys`` is empty and ``all_keys`` is false.
        """
        if not keys and not all_keys:
            raise ValueError("delete needs keys or all_keys=True")
        return cls("delete", table, keys=keys, all_keys=all_keys)

    @property
    def mutation_count(self) -> int:
        """Mutations counted by Spanner, excluding secondary index entries."""
        if self.kind == "delete":
            return 1 if self.all_keys else len(self.keys)
        return len(self.columns) * len(self.values)


@dataclass(frozen=True, slots=True)
class CommitResult:
    """The outcome of a commit.

    Attributes:
        commit_timestamp: When the transaction committed, or ``None`` if nothing was written.
    """

    commit_timestamp: dt.datetime | None = None


@dataclass(frozen=True, slots=True)
class BatchWriteResult:
    """The outcome of one ``BatchWrite`` response.

    Attributes:
        indexes: Positions of the mutation groups this response covers.
        ok: Whether those groups committed.
        message: Error message when ``ok`` is false.
        commit_timestamp: Commit timestamp of the groups when ``ok`` is true.
    """

    indexes: tuple[int, ...]
    ok: bool
    message: str = ""
    commit_timestamp: dt.datetime | None = None


class ReadOnlyTransaction(ABC):
    """A multi-use read-only snapshot: every read sees the same timestamp."""

    @abstractmethod
    async def execute_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> ResultSet:
        """Run a query in the snapshot."""


class ReadWriteTransaction(ABC):
    """An interactive read-write transaction.

    The caller must end it with :meth:`commit` or :meth:`rollback`; the
    backend releases the session in both cases.
    """

    @abstractmethod
    async def execute_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> ResultSet:
        """Run a query, or DML with ``THEN RETURN``, and return its rows."""

    @abstractmethod
    async def execute_update(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> int:
        """Run a DML statement and return the number of affected rows."""

    @abstractmethod
    async def batch_update(self, statements: Sequence[Statement]) -> list[int]:
        """Run DML statements in one round trip and return each row count.

        Raises:
            aiospanner.errors.DatabaseError: If a statement fails; earlier
                statements stay applied in the transaction.
        """

    @abstractmethod
    def buffer(self, mutations: Sequence[Mutation]) -> None:
        """Buffer mutations to apply at commit, after the DML already run."""

    @abstractmethod
    async def commit(self) -> CommitResult:
        """Commit the transaction."""

    @abstractmethod
    async def rollback(self) -> None:
        """Roll the transaction back. Safe to call more than once."""

    @property
    @abstractmethod
    def has_writes(self) -> bool:
        """Whether the transaction ran DML or buffered mutations."""

    @property
    @abstractmethod
    def transaction_id(self) -> bytes | None:
        """The id Spanner gave the transaction, or ``None`` before its first statement.

        After an abort, pass it as ``retry_of`` to :meth:`Backend.begin` for the
        transaction that retries the work.
        """


TransactionFn = Callable[[ReadWriteTransaction], Awaitable[T]]


class Backend(ABC):
    """Access to one Spanner database through a specific client implementation."""

    def __init__(self, config: DatabaseConfig) -> None:
        self.config = config

    @abstractmethod
    async def open(self) -> None:
        """Create the client and resolve the database. Idempotent."""

    @abstractmethod
    async def close(self) -> None:
        """Release sessions, channels and threads. Idempotent."""

    @abstractmethod
    async def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> ResultSet:
        """Run a query in a single-use read-only transaction."""

    @abstractmethod
    def stream_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> AsyncIterator[tuple[Any, ...]]:
        """Stream the rows of a query without materializing the whole result."""

    @abstractmethod
    def read_only_transaction(
        self, options: ReadOptions | None = None
    ) -> AbstractAsyncContextManager[ReadOnlyTransaction]:
        """Open a multi-use read-only snapshot."""

    @abstractmethod
    async def begin(
        self,
        options: TransactionOptions | None = None,
        *,
        retry_of: bytes | None = None,
    ) -> ReadWriteTransaction:
        """Start an interactive read-write transaction.

        Args:
            options: Tag, priority, isolation and commit options.
            retry_of: The :attr:`ReadWriteTransaction.transaction_id` of an
                aborted transaction that this one retries. Spanner raises the
                lock priority of a retry that names the transaction it replaces,
                which keeps a contended unit of work from being aborted forever.
        """

    @abstractmethod
    async def run_in_transaction(
        self,
        fn: TransactionFn[T],
        options: TransactionOptions | None = None,
        *,
        timeout: float | None = None,
    ) -> T:
        """Run ``fn`` in a read-write transaction, retrying it when Spanner aborts."""

    @abstractmethod
    async def commit_mutations(
        self, mutations: Sequence[Mutation], options: TransactionOptions | None = None
    ) -> CommitResult:
        """Apply mutations atomically in one commit, without reading."""

    @abstractmethod
    async def batch_write(
        self,
        groups: Sequence[Sequence[Mutation]],
        options: TransactionOptions | None = None,
    ) -> list[BatchWriteResult]:
        """Apply independent mutation groups with ``BatchWrite``; not atomic across groups."""

    @abstractmethod
    async def execute_partitioned_dml(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
    ) -> int:
        """Run partitioned DML and return the lower bound of affected rows."""

    @abstractmethod
    async def update_ddl(self, statements: Sequence[str], *, timeout: float | None = None) -> None:
        """Apply schema statements and wait for the long-running operation.

        Args:
            statements: DDL statements.
            timeout: Seconds to wait for the operation; ``None`` waits until it
                ends. When the wait times out the operation keeps running.
        """
