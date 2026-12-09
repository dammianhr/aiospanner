"""Rewrite ``version`` in pyproject.toml to a unique development version.

Usage: ``python dev_version.py <pyproject.toml> <timestamp>``

TestPyPI rejects a version it already has, so every build of ``develop`` needs
its own. The release part of ``version`` is kept (``0.2.0`` or ``0.2.0rc1``
both give ``0.2.0``) and ``.dev<timestamp>`` is appended. A development version
sorts before the release it belongs to. Prints the new version.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_VERSION = re.compile(r'^version = "(\d+(?:\.\d+)*)[^"]*"$', re.MULTILINE)


def main(path: Path, stamp: str) -> str:
    """Rewrite the project version in ``path`` and return it.

    Args:
        path: The pyproject.toml to change.
        stamp: Digits that make the version unique and ordered, such as the
            UTC time of the commit as ``YYYYMMDDHHMMSS``.

    Returns:
        The new version.

    Raises:
        SystemExit: If ``stamp`` is not digits or ``path`` has no ``version``
            line.
    """
    if not stamp.isdigit():
        raise SystemExit(f"The timestamp must be digits, got {stamp!r}")
    text = path.read_text(encoding="utf-8")
    match = _VERSION.search(text)
    if match is None:
        raise SystemExit(f"No `version = \"...\"` line in {path}")
    version = f"{match.group(1)}.dev{stamp}"
    path.write_text(
        text[: match.start()] + f'version = "{version}"' + text[match.end() :],
        encoding="utf-8",
    )
    return version


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print(main(Path(sys.argv[1]), sys.argv[2]))
