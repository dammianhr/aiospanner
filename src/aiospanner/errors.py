"""Exception hierarchy shared by the data API, the DB-API and the dialect.

The classes follow PEP 249 so SQLAlchemy can wrap them in its own
``sqlalchemy.exc.DBAPIError`` subclasses. :func:`translate_error` maps the
``google.api_core`` and ``google.auth`` exceptions raised by the Spanner client onto this hierarchy,
keeping the original exception as ``__cause__``.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from google.api_core import exceptions as gexc
from google.auth import exceptions as auth_exc

if TYPE_CHECKING:
    from aiospanner.backends.base import BatchWriteResult
    from aiospanner.database import WriteResult

__all__ = [
    "ConfigurationError",
    "DataError",
    "DatabaseError",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "InvalidVectorQueryError",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "TransactionAbortedError",
    "Warning",
    "retry_delay_for",
    "translate_error",
]


class Warning(Exception):
    """Important warnings, such as data truncation (PEP 249)."""


class Error(Exception):
    """Base class of every aiospanner database error (PEP 249).

    Attributes:
        partial_result: Set when the error interrupted a write that
            :class:`~aiospanner.Database` had split into several commits: the
            :class:`~aiospanner.WriteResult` of the commits that were applied.
            ``None`` for every other error.
        partial_batch_results: Set when the ``BatchWrite`` stream failed after
            Spanner had answered for some groups: the
            :class:`~aiospanner.BatchWriteResult` of those answers, which say what
            was committed. ``None`` when nothing had been answered yet.
    """

    partial_result: WriteResult | None = None
    partial_batch_results: list[BatchWriteResult] | None = None


class InterfaceError(Error):
    """Misuse of the database interface rather than a database failure."""


class DatabaseError(Error):
    """Error reported by Spanner."""


class DataError(DatabaseError):
    """A value is out of range or cannot be converted to the column type."""


class OperationalError(DatabaseError):
    """Transient or environmental failure.

    Unavailable, deadline, quota, abort, or missing or invalid credentials.
    """


class IntegrityError(DatabaseError):
    """A constraint was violated: duplicate key, foreign key or check constraint."""


class InternalError(DatabaseError):
    """Spanner reported an internal error."""


class ProgrammingError(DatabaseError):
    """Invalid SQL, unknown table or column, or an invalid operation for the state.

    Also raised when the caller lacks the privileges for the operation
    (``PERMISSION_DENIED``), as other PEP 249 drivers do.
    """


class NotSupportedError(DatabaseError):
    """The operation is not supported by Spanner or by aiospanner."""


class TransactionAbortedError(OperationalError):
    """Spanner aborted the read-write transaction; the whole unit of work can be retried.

    Attributes:
        retry_delay: Seconds Spanner asked the client to wait before retrying,
            or ``None`` when the error carried no ``RetryInfo``.
        transaction_id: Id of the aborted transaction, set when the abort
            surfaced through a DB-API connection or ``Database.transaction()``
            and the transaction had begun. Pass it as ``retry_of`` to the
            transaction that retries the work, so Spanner gives the retry a
            higher lock priority.
    """

    def __init__(
        self,
        message: str,
        *,
        retry_delay: float | None = None,
        transaction_id: bytes | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_delay = retry_delay
        self.transaction_id = transaction_id


class ConfigurationError(ValueError):
    """Invalid configuration: bad database path, unknown backend or option."""


class InvalidVectorQueryError(ValueError):
    """A vector search query violates the rules Spanner enforces for it."""


# Spanner reports constraint violations with generic status codes, so the
# message tells them apart: a foreign key or NOT NULL violation is
# FAILED_PRECONDITION and a check constraint violation is OUT_OF_RANGE.
_INTEGRITY_HINTS = (
    "already exists",
    "foreign key",
    "check constraint",
    "unique",
    "duplicate",
    "null value for column",
    "not null column",
    "must not be null",  # "name must not be NULL in table pets."
)
_DATA_HINTS = ("exceeds the maximum size",)
# "Duplicate name in schema: t" answers a CREATE of an existing object: a DDL mistake, not data.
_SCHEMA_NAME_CLASH = "in schema"
_UNREACHABLE_AUTH_HINT = "could not reach the credentials endpoint"


@dataclass(frozen=True)
class _Rule:
    """Maps client exceptions of ``kinds`` to ``error``.

    With ``phrases``, the rule applies only when the lower-cased message holds
    one of them. Rules are tried in order and the first match wins, so a
    phrase rule comes before the catch-all rule of the same kind.
    """

    kinds: tuple[type[BaseException], ...]
    error: type[Error]
    phrases: tuple[str, ...] = ()

    def matches(self, exc: BaseException, lowered: str) -> bool:
        if not isinstance(exc, self.kinds):
            return False
        return not self.phrases or any(phrase in lowered for phrase in self.phrases)


# The one table of how Spanner's status codes, and the messages that refine
# them, map to PEP 249 errors; the emulator and the service share it.
_RULES: tuple[_Rule, ...] = (
    _Rule((gexc.AlreadyExists,), IntegrityError),
    _Rule((gexc.FailedPrecondition,), ProgrammingError, (_SCHEMA_NAME_CLASH,)),
    _Rule((gexc.FailedPrecondition,), IntegrityError, _INTEGRITY_HINTS),
    _Rule((gexc.FailedPrecondition,), DataError, _DATA_HINTS),
    _Rule((gexc.FailedPrecondition,), ProgrammingError),
    _Rule((gexc.OutOfRange,), IntegrityError, ("check constraint",)),
    _Rule((gexc.OutOfRange,), DataError),
    _Rule((gexc.InvalidArgument, gexc.NotFound, gexc.PermissionDenied), ProgrammingError),
    _Rule((gexc.MethodNotImplemented,), NotSupportedError),
    _Rule((gexc.InternalServerError,), InternalError),
    _Rule(
        (
            gexc.ServiceUnavailable,
            gexc.DeadlineExceeded,
            gexc.ResourceExhausted,
            gexc.Cancelled,
            gexc.Unauthenticated,
            TimeoutError,
            # The client gave up retrying a transient failure; its message names the cause.
            gexc.RetryError,
        ),
        OperationalError,
    ),
)
# The first class that matches gives the hint; the groups do not overlap in google-auth.
_AUTH_HINTS: tuple[tuple[type[Exception], str], ...] = (
    (
        auth_exc.DefaultCredentialsError,
        "set up Application Default Credentials or pass credentials in the configuration",
    ),
    (
        auth_exc.RefreshError,
        "the credentials could not be refreshed; they may be expired or revoked",
    ),
    (auth_exc.TransportError, _UNREACHABLE_AUTH_HINT),
    (auth_exc.TimeoutError, _UNREACHABLE_AUTH_HINT),
)


def translate_error(exc: BaseException) -> Error:
    """Map an exception raised by the Spanner client to the PEP 249 hierarchy.

    Args:
        exc: The exception raised by ``google-cloud-spanner``, ``google-api-core``
            or ``google-auth``.

    Returns:
        An :class:`Error`: ``exc`` itself when it already is one, otherwise a new
        instance. The caller raises it ``from exc`` so the original exception
        stays available as ``__cause__``. A ``google-auth``
        error becomes an :class:`OperationalError`; for missing credentials, a
        failed refresh or an unreachable credentials endpoint the message adds
        a hint.
    """
    if isinstance(exc, Error):
        return exc
    message = str(exc)
    # Before the ValueError branch: some google-auth errors also subclass ValueError or TypeError.
    if isinstance(exc, auth_exc.GoogleAuthError):
        hint = next((hint for kind, hint in _AUTH_HINTS if isinstance(exc, kind)), None)
        # Metadata-server credentials wrap an unreachable endpoint in a RefreshError.
        if isinstance(exc, auth_exc.RefreshError) and isinstance(
            exc.__cause__, auth_exc.TransportError
        ):
            hint = _UNREACHABLE_AUTH_HINT
        return OperationalError(f"{message} ({hint})" if hint else message)
    if isinstance(exc, gexc.Aborted):
        return TransactionAbortedError(message, retry_delay=retry_delay_for(exc))
    lowered = message.lower()
    rule = next((rule for rule in _RULES if rule.matches(exc, lowered)), None)
    if rule is not None:
        return rule.error(message)
    if isinstance(exc, gexc.GoogleAPICallError):
        mapped = _from_operation_status(exc)
        if mapped is not None:
            return translate_error(mapped)
        return DatabaseError(message)
    if isinstance(exc, ValueError | TypeError):
        return ProgrammingError(message)
    return InterfaceError(message)


def _from_operation_status(exc: gexc.GoogleAPICallError) -> gexc.GoogleAPICallError | None:
    """Rebuild the typed exception of a failed long-running operation.

    The operation of a schema update fails with a bare ``GoogleAPICallError``
    that carries the ``google.rpc.Status`` in ``errors`` and no ``code``, so
    the status code is the only thing that says what went wrong.

    Args:
        exc: The exception raised by ``operation.result()``.

    Returns:
        The exception ``google-api-core`` maps the status code to, or ``None``
        when ``exc`` has a code of its own, carries no status or has an unmapped code.
    """
    if type(exc) is not gexc.GoogleAPICallError:
        return None
    for status in exc.errors or ():
        code = getattr(status, "code", None)
        if isinstance(code, int) and code != 0:
            mapped = gexc.from_grpc_status(code, getattr(status, "message", "") or exc.message)
            return None if type(mapped) is gexc.GoogleAPICallError else mapped
    return None


def retry_delay_for(exc: BaseException) -> float | None:
    """Return the retry delay Spanner attached to an aborted transaction.

    Spanner sends a ``google.rpc.RetryInfo`` message in the trailing metadata of
    an ``ABORTED`` status. ``google-api-core`` keeps the gRPC call in
    ``errors``/``response`` and may also parse it into ``details``.

    Args:
        exc: The exception to inspect.

    Returns:
        The delay in seconds, or ``None`` when the exception carries no ``RetryInfo``.
    """
    for detail in getattr(exc, "details", None) or ():
        delay = getattr(detail, "retry_delay", None)
        if delay is not None:
            return _duration_seconds(delay)
    candidates: list[Any] = [*(getattr(exc, "errors", None) or ()), getattr(exc, "response", None)]
    for call in candidates:
        trailing = getattr(call, "trailing_metadata", None)
        if not callable(trailing):
            continue
        try:
            metadata = dict(trailing() or ())
        except (TypeError, ValueError):  # metadata shape varies across grpc versions
            continue
        raw = metadata.get("google.rpc.retryinfo-bin")
        if raw:
            from google.rpc.error_details_pb2 import RetryInfo

            info = RetryInfo()
            info.ParseFromString(raw)
            return _duration_seconds(info.retry_delay)
    return None


def _backoff_delay(attempt: int, *, base: float = 0.05, cap: float = 5.0) -> float:
    """Exponential backoff with full jitter, used when Spanner gives no delay.

    Args:
        attempt: Zero-based attempt number that just failed.
        base: Delay of the first retry, in seconds.
        cap: Upper bound for the delay, in seconds.

    Returns:
        A random delay between 0 and ``min(cap, base * 2**attempt)`` seconds.
    """
    return random.uniform(0, min(cap, base * (2**attempt)))


def _duration_seconds(duration: Any) -> float:
    return float(getattr(duration, "seconds", 0)) + float(getattr(duration, "nanos", 0)) / 1e9
