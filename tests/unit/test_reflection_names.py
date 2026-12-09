"""Reflection keys its results by the names SQLAlchemy asked for."""

from __future__ import annotations

from typing import Any

from aiospanner.sqlalchemy.reflection import SpannerReflectionMixin, _keyed_as_requested


class Dialect(SpannerReflectionMixin):
    """Stores ``Singers`` and ``albums``; records the names each query gets."""

    def __init__(self, *, ignore_case: bool = True) -> None:
        self._names_ignore_case = ignore_case
        self.queried: list[list[str] | None] = []

    def get_table_names(self, connection: Any, **kw: Any) -> list[str]:
        return ["Singers", "albums"]

    def get_view_names(self, connection: Any, **kw: Any) -> list[str]:
        return []

    @_keyed_as_requested
    def get_multi_things(
        self, connection: Any, *, filter_names: list[str] | None = None, **kw: Any
    ) -> list[tuple[tuple[None, str], str]]:
        self.queried.append(None if filter_names is None else list(filter_names))
        stored = ["Singers", "albums"] if filter_names is None else filter_names
        return [((None, name), f"of {name}") for name in stored if name in {"Singers", "albums"}]


def test_mixed_spellings_keep_every_name() -> None:
    dialect = Dialect()
    result = dialect.get_multi_things(None, filter_names=["albums", "singers"])
    assert dialect.queried == [["albums", "Singers"]]
    assert sorted(result) == [((None, "albums"), "of albums"), ((None, "singers"), "of Singers")]


def test_two_spellings_of_one_name_both_answer() -> None:
    dialect = Dialect()
    result = dialect.get_multi_things(None, filter_names=["ALBUMS", "Albums", "albums"])
    assert dialect.queried == [["albums"]]
    assert sorted(name for (_, name), _ in result) == ["ALBUMS", "Albums", "albums"]


def test_exact_names_and_no_filter_pass_through() -> None:
    dialect = Dialect()
    assert len(dialect.get_multi_things(None, filter_names=["Singers"])) == 1
    assert len(dialect.get_multi_things(None)) == 2
    assert dialect.queried == [["Singers"], None]


def test_postgresql_names_stay_exact() -> None:
    dialect = Dialect(ignore_case=False)
    assert dialect.get_multi_things(None, filter_names=["singers"]) == []
    assert dialect.queried == [["singers"]]
