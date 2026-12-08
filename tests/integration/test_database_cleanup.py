import asyncio

import pytest

from aiospanner.config import DatabasePath
from aiospanner.testing.emulator import _client, emulator_host
from aiospanner.testing.pytest_plugin import DatabaseFactory

pytestmark = pytest.mark.integration

# Filled by the first test below and checked by the second, after the
# spanner_database_path fixture of the first has been torn down.
_torn_down: list[DatabasePath] = []


async def _exists(path: DatabasePath) -> bool:
    host = emulator_host()
    assert host is not None

    def check() -> bool:
        return bool(_client(path, host).instance(path.instance).database(path.database).exists())

    return await asyncio.to_thread(check)


async def test_factory_drop_removes_the_database(
    spanner_database_factory: DatabaseFactory,
) -> None:
    path = await spanner_database_factory()
    assert await _exists(path)
    await spanner_database_factory.drop(path)
    assert not await _exists(path)


async def test_database_path_records_its_database(spanner_database_path: DatabasePath) -> None:
    assert await _exists(spanner_database_path)
    _torn_down.append(spanner_database_path)


async def test_database_path_is_dropped_when_its_test_ends() -> None:
    if not _torn_down:
        pytest.skip("runs after test_database_path_records_its_database")
    assert not await _exists(_torn_down[0])
