"""Run every example under docs_src/, so the code in the docs stays correct.

Each example is a script with ``async def main() -> None`` that reads its
engine URL from ``DATABASE_URL``. The unit tests import every file; the
integration tests run ``main()`` against a fresh emulator database on both
backends.
"""

import functools
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType

import pytest

from aiospanner.testing import create_database, drop_database

DOCS_SRC = Path(__file__).resolve().parents[2] / "docs_src"
EXAMPLES = sorted(
    path for path in DOCS_SRC.rglob("*.py") if not path.name.startswith(("test_", "conftest"))
)
IDS = [str(path.relative_to(DOCS_SRC)) for path in EXAMPLES]


@functools.cache
def load(path: Path) -> ModuleType:
    """Import a docs_src file once, under a unique module name.

    Importing a file twice would declare its tables twice, which SQLModel's
    global metadata rejects.
    """
    name = "docs_src_" + "_".join(path.relative_to(DOCS_SRC).with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_examples_found() -> None:
    assert EXAMPLES, f"no examples under {DOCS_SRC}"


@pytest.mark.parametrize("path", EXAMPLES, ids=IDS)
def test_example_imports(path: Path) -> None:
    load(path)


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["native", "threaded"])
@pytest.mark.parametrize("path", EXAMPLES, ids=IDS)
async def test_example_runs(path: Path, backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    module = load(path)
    main = getattr(module, "main", None)
    if main is None or not inspect.iscoroutinefunction(main):
        pytest.skip("no async main(): covered by its own test")
    # Each run drops its database at once: the emulator allows 100 per instance.
    database = await create_database()
    try:
        monkeypatch.setenv("DATABASE_URL", f"spanner+aiospanner:///{database}?backend={backend}")
        monkeypatch.setenv("AIOSPANNER_BACKEND", backend)
        await main()
    finally:
        await drop_database(database)
