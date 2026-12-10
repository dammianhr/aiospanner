"""The release script of .github/scripts decides what a push to main publishes."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "release.py"
_CHANGELOG = """# Changelog

## [Unreleased]

### Added

- Next.

## [0.2.2] - 2026-12-12

### Fixed

- A fix.

## [0.2.1] - 2026-12-10

- Older.

[Unreleased]: https://example.com/compare/v0.2.2...HEAD
[0.2.2]: https://example.com/compare/v0.2.1...v0.2.2
"""


@pytest.fixture(scope="module")
def release() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_script", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_section_stops_at_the_next_heading(release: ModuleType) -> None:
    assert release.changelog_section(_CHANGELOG, "0.2.2") == "### Fixed\n\n- A fix."


def test_the_last_section_stops_at_the_link_references(release: ModuleType) -> None:
    assert (
        release.changelog_section(
            _CHANGELOG.replace("## [0.2.1] - 2026-12-10", "## [0.2.1] - 2026-12-10\n\n- x"), "0.2.1"
        )
        is not None
    )
    last = "## [0.1.0] - 2026-01-01\n\n- First.\n\n[0.1.0]: https://example.com\n"
    assert release.changelog_section(last, "0.1.0") == "- First."


def test_a_version_without_a_dated_heading_has_no_section(release: ModuleType) -> None:
    assert release.changelog_section(_CHANGELOG, "0.3.0") is None
    assert release.changelog_section(_CHANGELOG, "Unreleased") is None


def test_a_dated_version_without_a_tag_is_a_release(release: ModuleType) -> None:
    assert release.is_release("0.2.2", _CHANGELOG, {"v0.2.1"}) is True


def test_a_tagged_version_is_not_released_again(release: ModuleType) -> None:
    assert release.is_release("0.2.2", _CHANGELOG, {"v0.2.2"}) is False


def test_a_version_bumped_before_its_changelog_section_is_not_a_release(
    release: ModuleType,
) -> None:
    assert release.is_release("0.3.0", _CHANGELOG, set()) is False


def test_a_development_version_is_not_a_release(release: ModuleType) -> None:
    assert (
        release.is_release("0.2.2.dev3", _CHANGELOG.replace("[0.2.2]", "[0.2.2.dev3]"), set())
        is False
    )
