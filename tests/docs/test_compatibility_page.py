"""The compatibility page states the versions that ``pyproject.toml`` and the CI pin."""

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_PAGE = (ROOT / "docs" / "reference" / "compatibility.md").read_text()
_PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]


def test_the_page_lists_every_runtime_dependency() -> None:
    for specifier in _PYPROJECT["dependencies"]:
        assert f"`{specifier}`" in _PAGE, f"compatibility.md does not state {specifier}"


def test_the_page_lists_every_extra() -> None:
    for specifiers in _PYPROJECT["optional-dependencies"].values():
        for specifier in specifiers:
            assert f"`{specifier}`" in _PAGE, f"compatibility.md does not state {specifier}"


def test_the_page_states_the_supported_pythons() -> None:
    versions = sorted(
        c.rsplit(" :: ", 1)[1]
        for c in _PYPROJECT["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c)
    )
    assert versions, "pyproject.toml lists no Python version classifier"
    assert f"{versions[0]} to {versions[-1]}" in _PAGE
    assert _PYPROJECT["requires-python"] == f">={versions[0]}"


def test_the_page_states_the_emulator_image_of_the_tests() -> None:
    compose = (ROOT / "docker" / "compose.yml").read_text()
    match = re.search(r"cloud-spanner-emulator/emulator:([^@\s]+)", compose)
    assert match is not None, "docker/compose.yml pins no emulator image"
    assert match.group(1) in _PAGE


def test_ci_runs_the_emulator_image_of_docker_compose() -> None:
    ci = ROOT / ".github" / "workflows" / "ci.yml"
    if not ci.exists():
        pytest.skip("the sdist does not include the workflows")
    image = re.compile(r"cloud-spanner-emulator/emulator:\S+")
    compose = image.search((ROOT / "docker" / "compose.yml").read_text())
    workflow = image.search(ci.read_text())
    assert compose is not None
    assert workflow is not None
    assert workflow.group(0) == compose.group(0), (
        "ci.yml and docker/compose.yml run different emulators"
    )
