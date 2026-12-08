"""Connection configuration: database paths, backends and client options."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from aiospanner.errors import ConfigurationError

__all__ = ["EMULATOR_HOST_ENV", "BackendKind", "DatabaseConfig", "DatabasePath", "DialectKind"]

EMULATOR_HOST_ENV = "SPANNER_EMULATOR_HOST"

BackendKind = Literal["native", "threaded"]
DialectKind = Literal["googlesql", "postgresql"]

_PATH_RE = re.compile(
    r"^projects/(?P<project>[^/]+)/instances/(?P<instance>[^/]+)/databases/(?P<database>[^/?]+)$"
)
_BACKENDS: tuple[BackendKind, ...] = ("native", "threaded")
_DIALECTS: tuple[DialectKind, ...] = ("googlesql", "postgresql")


def _emulator_host_from_env() -> str | None:
    # An empty value means "no emulator" here; the backend still rejects it at open.
    return os.environ.get(EMULATOR_HOST_ENV) or None


@dataclass(frozen=True, slots=True)
class DatabasePath:
    """Fully qualified Spanner database name.

    Attributes:
        project: Google Cloud project id.
        instance: Spanner instance id.
        database: Spanner database id.
    """

    project: str
    instance: str
    database: str

    @classmethod
    def parse(cls, value: str) -> DatabasePath:
        """Parse ``projects/<p>/instances/<i>/databases/<d>``.

        Args:
            value: The resource name, with or without a leading slash.

        Returns:
            The parsed path.

        Raises:
            ConfigurationError: If the value does not match the resource name format.
        """
        match = _PATH_RE.match(value.strip().lstrip("/"))
        if match is None:
            raise ConfigurationError(
                f"invalid Spanner database path {value!r}; expected "
                "'projects/<project>/instances/<instance>/databases/<database>'"
            )
        return cls(**match.groupdict())

    def __str__(self) -> str:
        return f"projects/{self.project}/instances/{self.instance}/databases/{self.database}"


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    """Everything a backend needs to open a database.

    Attributes:
        path: The database to connect to.
        backend: ``"native"`` uses the asyncio client of ``google-cloud-spanner``
            (marked experimental upstream); ``"threaded"`` runs the stable
            synchronous client in a bounded thread pool.
        emulator_host: ``host:port`` of the Spanner emulator. Defaults to the
            ``SPANNER_EMULATOR_HOST`` environment variable; an empty value counts
            as unset. ``google-cloud-spanner`` reads that variable itself and
            ignores any other host, so this field cannot override it. Opening a
            backend raises :class:`~aiospanner.errors.ConfigurationError` when
            the variable is present, even empty, and this field is ``None``, or
            when the variable is non-empty and differs from this field. Unset
            the variable to reach Cloud Spanner, or to use a different emulator.
        credentials: Explicit ``google.auth`` credentials. ``None`` uses
            Application Default Credentials (or anonymous credentials for the
            emulator). Left out of ``repr()``.
        database_role: Fine-grained access control role, if any.
        max_workers: Thread pool size for the threaded backend. ``None`` uses
            ``min(32, cpu_count + 4)``.
        client_options: Extra keyword arguments for the Spanner ``Client``
            constructor. Left out of ``repr()``, since they can hold an API key.
        dialect: The SQL dialect of the database: ``"googlesql"`` (default) or
            ``"postgresql"`` for a database created with the PostgreSQL
            interface. It decides how parameters are typed and how statements
            are classified and split; the SQLAlchemy dialect checks it against
            the database when it connects.
    """

    path: DatabasePath
    backend: BackendKind = "native"
    emulator_host: str | None = field(default_factory=_emulator_host_from_env)
    # Kept out of repr() so that a logged config or traceback carries no secret.
    credentials: Any = field(default=None, repr=False)
    database_role: str | None = None
    max_workers: int | None = None
    client_options: Mapping[str, Any] = field(default_factory=dict, repr=False)
    dialect: DialectKind = "googlesql"

    def __post_init__(self) -> None:
        if self.backend not in _BACKENDS:
            raise ConfigurationError(
                f"unknown backend {self.backend!r}; expected one of {', '.join(_BACKENDS)}"
            )
        if self.dialect not in _DIALECTS:
            raise ConfigurationError(
                f"unknown dialect {self.dialect!r}; expected one of {', '.join(_DIALECTS)}"
            )
        if self.max_workers is not None and self.max_workers < 1:
            raise ConfigurationError("max_workers must be a positive integer")

    @classmethod
    def from_path(
        cls,
        path: str | DatabasePath,
        *,
        backend: str = "native",
        **options: Any,
    ) -> DatabaseConfig:
        """Build a configuration from a resource name and keyword options.

        Args:
            path: ``projects/<p>/instances/<i>/databases/<d>`` or a :class:`DatabasePath`.
            backend: ``"native"`` or ``"threaded"``.
            **options: Any other :class:`DatabaseConfig` field.

        Returns:
            The configuration.

        Raises:
            ConfigurationError: If the path or the value of an option is invalid.
            TypeError: If ``options`` names a field that ``DatabaseConfig`` does not have.
        """
        parsed = path if isinstance(path, DatabasePath) else DatabasePath.parse(path)
        # __post_init__ rejects a name that is not a backend.
        return cls(path=parsed, backend=cast(BackendKind, backend), **options)
