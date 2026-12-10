"""The PEP 249 constructors of aiospanner.dbapi."""

from __future__ import annotations

import datetime as dt

from aiospanner import dbapi
from aiospanner.params import infer_param_type

_TICKS = 1_767_225_600.5  # 2026-01-01 00:00:00.5 UTC


def test_the_constructors_build_standard_values() -> None:
    assert dbapi.Date(2026, 1, 2) == dt.date(2026, 1, 2)
    assert dbapi.Time(1, 2, 3) == dt.time(1, 2, 3)
    assert dbapi.Timestamp(2026, 1, 2, 3, 4, 5) == dt.datetime(2026, 1, 2, 3, 4, 5)
    assert dbapi.Binary(b"ab") == b"ab"


def test_the_ticks_constructors_use_utc() -> None:
    assert dbapi.DateFromTicks(_TICKS) == dt.date(2026, 1, 1)
    assert dbapi.TimeFromTicks(_TICKS) == dt.time(0, 0, 0, 500_000)
    assert dbapi.TimestampFromTicks(_TICKS) == dt.datetime(
        2026, 1, 1, 0, 0, 0, 500_000, tzinfo=dt.UTC
    )


def test_the_values_they_build_bind_as_spanner_types() -> None:
    assert infer_param_type(dbapi.Date(2026, 1, 2)).code.name == "DATE"
    assert infer_param_type(dbapi.Timestamp(2026, 1, 2, 3, 4, 5)).code.name == "TIMESTAMP"
    assert infer_param_type(dbapi.TimestampFromTicks(_TICKS)).code.name == "TIMESTAMP"
    assert infer_param_type(dbapi.Binary(b"ab")).code.name == "BYTES"


def test_the_constructors_are_exported() -> None:
    for name in (
        "Date",
        "Time",
        "Timestamp",
        "Binary",
        "DateFromTicks",
        "TimeFromTicks",
        "TimestampFromTicks",
    ):
        assert name in dbapi.__all__
        assert hasattr(dbapi, name)
