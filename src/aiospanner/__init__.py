"""Async Cloud Spanner toolkit.

aiospanner provides a SQLAlchemy 2 asyncio dialect (``spanner+aiospanner``), a
data API for mutations and partitioned DML, vector search helpers, Alembic
integration and FastAPI dependencies, all on top of the official
``google-cloud-spanner`` client.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("aiospanner")
except PackageNotFoundError:  # pragma: no cover - only when running from a source tree
    __version__ = "0.0.0"

__all__ = ["__version__"]
