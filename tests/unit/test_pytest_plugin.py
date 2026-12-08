import pytest

from aiospanner.config import DatabasePath
from aiospanner.testing import pytest_plugin
from aiospanner.testing.pytest_plugin import DatabaseFactory


class FakeEmulator:
    def __init__(self) -> None:
        self.live: list[DatabasePath] = []
        self.failing_drops = 0
        self.count = 0
        self.dialects: list[str] = []

    async def create(self, ddl=(), dialect="googlesql") -> DatabasePath:
        self.count += 1
        self.dialects.append(dialect)
        path = DatabasePath("p", "i", f"t{self.count}")
        self.live.append(path)
        return path

    async def drop(self, path: DatabasePath) -> None:
        if self.failing_drops:
            self.failing_drops -= 1
            raise RuntimeError("emulator unavailable")
        self.live.remove(path)


@pytest.fixture
def emulator(monkeypatch: pytest.MonkeyPatch) -> FakeEmulator:
    fake = FakeEmulator()
    monkeypatch.setattr(pytest_plugin, "create_database", fake.create)
    monkeypatch.setattr(pytest_plugin, "drop_database", fake.drop)
    return fake


async def test_dialect_reaches_the_emulator(emulator: FakeEmulator) -> None:
    factory = DatabaseFactory()
    await factory()
    await factory(dialect="postgresql")
    assert emulator.dialects == ["googlesql", "postgresql"]


async def test_drop_frees_the_database_at_once(emulator: FakeEmulator) -> None:
    factory = DatabaseFactory()
    first = await factory()
    second = await factory(["CREATE TABLE t (id INT64) PRIMARY KEY (id)"])
    await factory.drop(first)
    assert emulator.live == [second]
    await factory.drop_all()
    assert emulator.live == []


async def test_a_failed_drop_is_retried_at_the_end(emulator: FakeEmulator) -> None:
    factory = DatabaseFactory()
    path = await factory()
    emulator.failing_drops = 1
    await factory.drop(path)  # does not raise
    assert emulator.live == [path]
    await factory.drop_all()
    assert emulator.live == []


async def test_drop_all_goes_on_after_a_failure(emulator: FakeEmulator) -> None:
    factory = DatabaseFactory()
    paths = [await factory() for _ in range(3)]
    emulator.failing_drops = 1
    await factory.drop_all()
    assert len(emulator.live) == 1
    assert emulator.live[0] in paths
    await factory.drop_all()  # nothing left to drop
    assert len(emulator.live) == 1


async def test_dropping_twice_is_harmless(emulator: FakeEmulator) -> None:
    factory = DatabaseFactory()
    path = await factory()
    await factory.drop(path)
    await factory.drop(path)
    await factory.drop_all()
    assert emulator.live == []
