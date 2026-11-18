import json
import subprocess
import sys

import aiospanner

OPTIONAL_EXTRA_MODULES = ("fastapi", "alembic", "pydantic_settings", "numpy")

_IMPORT_CORE = f"""
import json
import sys

import aiospanner
import aiospanner.dbapi
import aiospanner.sqlalchemy

print(json.dumps(sorted(name for name in {OPTIONAL_EXTRA_MODULES!r} if name in sys.modules)))
"""


def test_version_is_exposed() -> None:
    assert aiospanner.__version__


def test_core_import_does_not_load_optional_extras() -> None:
    # A fresh interpreter: this test session may already have imported the extras.
    completed = subprocess.run(
        [sys.executable, "-c", _IMPORT_CORE],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == []
