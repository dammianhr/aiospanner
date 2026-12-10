"""Run the tests of the testing tutorial, which ``test_docs_src.py`` leaves out.

``docs_src/tutorial/testing`` holds a pytest suite, not a script with ``main()``,
so it runs in a child pytest with the same two outcomes the chapter shows: every
test passes on the emulator, and every test skips without it.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "docs_src" / "tutorial" / "testing"


def run_suite(emulator_host: str | None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "SPANNER_EMULATOR_HOST"}
    if emulator_host is not None:
        env["SPANNER_EMULATOR_HOST"] = emulator_host
    return subprocess.run(
        [sys.executable, "-m", "pytest", str(SUITE), "-q", "-p", "no:cacheprovider"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_suite_skips_without_the_emulator() -> None:
    result = run_suite(None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "5 skipped" in result.stdout
    assert "SPANNER_EMULATOR_HOST is not set" in result.stdout


@pytest.mark.integration
def test_suite_passes_on_the_emulator() -> None:
    result = run_suite(os.environ["SPANNER_EMULATOR_HOST"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "5 passed" in result.stdout
