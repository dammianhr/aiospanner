"""The pages of the guides give every heading an explicit anchor.

An explicit anchor, ``## Create rows { #create-rows }``, keeps the links to a heading working
when the heading is reworded. The rule is in CONTRIBUTING.md.
"""

import re
from pathlib import Path

import pytest

DOCS = Path(__file__).resolve().parents[2] / "docs"
FOLDERS = ("learn", "tutorial", "advanced", "how-to", "reference")
PAGES = sorted(page for folder in FOLDERS for page in (DOCS / folder).glob("*.md"))
HEADING = re.compile(r"^#{2,6} .+$")


def headings_without_anchor(text: str) -> list[str]:
    """Return the headings of ``text`` outside code fences that lack ``{ #anchor }``."""
    missing: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence and HEADING.match(line) and not re.search(r"\{ #[a-z0-9_-]+ \}$", line):
            missing.append(line)
    return missing


def test_there_are_pages_to_check() -> None:
    assert len(PAGES) >= 50


@pytest.mark.parametrize("page", PAGES, ids=lambda page: f"{page.parent.name}/{page.name}")
def test_every_heading_has_an_explicit_anchor(page: Path) -> None:
    assert headings_without_anchor(page.read_text()) == []


def test_the_check_detects_a_heading_without_an_anchor() -> None:
    text = "## With { #with }\n\n```\n## in a fence\n```\n\n### Without\n"
    assert headings_without_anchor(text) == ["### Without"]
