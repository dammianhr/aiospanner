import pytest

from aiospanner.sqlalchemy import run_transaction


@pytest.mark.parametrize("max_attempts", [0, -1])
async def test_max_attempts_must_be_at_least_one(max_attempts: int) -> None:
    async def unit(connection: object) -> None:
        raise AssertionError("the unit of work must not run")

    with pytest.raises(ValueError, match="max_attempts"):
        # The check comes before the target is used, so no engine is needed.
        await run_transaction(object(), unit, max_attempts=max_attempts)  # type: ignore[call-overload]
