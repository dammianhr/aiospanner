"""Alembic migrations for Spanner databases.

Install the extra (``pip install "aiospanner[alembic]"``) and point Alembic at an
engine URL of the dialect. Importing this package registers :class:`SpannerImpl`
under the dialect name ``spanner``, which serves GoogleSQL and PostgreSQL-dialect
databases alike. The SQLAlchemy dialect imports it by itself when Alembic is
installed, so ``alembic upgrade head`` needs no import in ``env.py``; import it
yourself only to use Alembic's Python API without creating an engine first.

Use Alembic's own async ``env.py`` template: an ``AsyncEngine`` and
``connection.run_sync(...)``. ``examples/alembic`` has a complete project.
"""

from __future__ import annotations

try:
    import alembic  # noqa: F401
except ImportError as error:  # pragma: no cover - exercised only without the extra
    raise ImportError(
        'aiospanner.alembic needs Alembic: pip install "aiospanner[alembic]"'
    ) from error

from aiospanner.alembic import autogenerate as _autogenerate  # noqa: F401  registers the comparators
from aiospanner.alembic import ops as _ops  # noqa: F401  registers the property graph operations
from aiospanner.alembic.impl import SpannerImpl

__all__ = ["SpannerImpl"]
