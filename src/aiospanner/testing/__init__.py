"""Testing utilities: emulator databases and a pytest plugin.

Enable the fixtures in a ``conftest.py`` with::

    pytest_plugins = ["aiospanner.testing.pytest_plugin"]
"""

from __future__ import annotations

from aiospanner.testing.emulator import (
    DEFAULT_INSTANCE,
    DEFAULT_PROJECT,
    create_database,
    drop_database,
    emulator_host,
)

__all__ = [
    "DEFAULT_INSTANCE",
    "DEFAULT_PROJECT",
    "create_database",
    "drop_database",
    "emulator_host",
]
