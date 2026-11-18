"""Backends: the layer that talks to ``google-cloud-spanner``.

Use :func:`create_backend` to build the backend a :class:`~aiospanner.config.DatabaseConfig`
asks for. Backend modules are imported lazily so that choosing the threaded
backend never imports the experimental asyncio client.
"""

from __future__ import annotations

from aiospanner.backends.base import (
    Backend,
    BatchWriteResult,
    Column,
    CommitResult,
    Mutation,
    ReadOnlyTransaction,
    ReadOptions,
    ReadWriteTransaction,
    ResultSet,
    Statement,
    TransactionOptions,
)
from aiospanner.config import DatabaseConfig

__all__ = [
    "Backend",
    "BatchWriteResult",
    "Column",
    "CommitResult",
    "Mutation",
    "ReadOnlyTransaction",
    "ReadOptions",
    "ReadWriteTransaction",
    "ResultSet",
    "Statement",
    "TransactionOptions",
    "create_backend",
]


def create_backend(config: DatabaseConfig) -> Backend:
    """Build an unopened backend for a configuration.

    Args:
        config: The connection configuration; ``config.backend`` picks the class.

    Returns:
        A :class:`~aiospanner.backends.native.NativeBackend` or a
        :class:`~aiospanner.backends.threaded.ThreadedBackend`. Call ``open()``
        before using it.
    """
    if config.backend == "threaded":
        from aiospanner.backends.threaded import ThreadedBackend

        return ThreadedBackend(config)
    from aiospanner.backends.native import NativeBackend

    return NativeBackend(config)
