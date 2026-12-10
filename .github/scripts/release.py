"""Decide whether a push to main is a release, and write its release notes.

Usage:
    python release.py plan      print ``release=...`` and ``version=...``
    python release.py notes X   print the changelog section of version X

``plan`` reads ``pyproject.toml``, ``CHANGELOG.md`` and the tags of the
checkout in the current directory. A push to ``main`` is a release when the
version is not a development version, ``CHANGELOG.md`` has a dated heading
``## [X.Y.Z] - YYYY-MM-DD`` for it, and no tag ``vX.Y.Z`` exists yet. Bumping
``version`` after a release, while the entries wait under ``Unreleased``, is
therefore not a release, and neither is a later push to ``main``.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

_REF_LINK = re.compile(r"^\[[^\]]+\]: ")


def project_version(pyproject: Path) -> str:
    """Return ``project.version`` of a pyproject.toml.

    Args:
        pyproject: The file to read.

    Returns:
        The version string.
    """
    return str(tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"])


def changelog_section(changelog: str, version: str) -> str | None:
    """Return the body of the dated changelog section of ``version``.

    Args:
        changelog: The text of CHANGELOG.md.
        version: The version, such as ``0.2.2``.

    Returns:
        The lines under ``## [version] - date``, up to the next version heading or
        the link references at the end, or ``None`` if there is no dated heading.
    """
    heading = re.compile(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}\s*$")
    body: list[str] = []
    found = False
    for line in changelog.splitlines():
        if not found:
            found = bool(heading.match(line))
        elif line.startswith("## [") or _REF_LINK.match(line):
            break
        else:
            body.append(line)
    return "\n".join(body).strip() if found else None


def is_release(version: str, changelog: str, tags: set[str]) -> bool:
    """Say whether a push to main with this state releases ``version``.

    Args:
        version: ``project.version``.
        changelog: The text of CHANGELOG.md.
        tags: The tags that exist.

    Returns:
        ``True`` if the version is final, has a dated changelog section and has no tag.
    """
    return (
        "dev" not in version
        and changelog_section(changelog, version) is not None
        and f"v{version}" not in tags
    )


def main(argv: list[str]) -> int:
    """Run the command in ``argv``.

    Args:
        argv: ``["plan"]`` or ``["notes", version]``.

    Returns:
        The exit status.
    """
    if argv[:1] == ["plan"] and len(argv) == 1:
        version = project_version(Path("pyproject.toml"))
        changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")
        tags = set(
            subprocess.run(
                ["git", "tag", "--list"], check=True, capture_output=True, text=True
            ).stdout.split()
        )
        print(f"version={version}")
        print(f"release={'true' if is_release(version, changelog, tags) else 'false'}")
        return 0
    if argv[:1] == ["notes"] and len(argv) == 2:
        notes = changelog_section(Path("CHANGELOG.md").read_text(encoding="utf-8"), argv[1])
        if notes is None:
            print(f"No dated section for {argv[1]} in CHANGELOG.md", file=sys.stderr)
            return 1
        print(notes)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
