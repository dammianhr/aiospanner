"""Show the version of the library in the site name.

The site is published from ``main`` only, so the ``version`` in ``pyproject.toml`` is
the latest release. The header and the title of each page then read
``aiospanner 0.2.0``, and ``extra.version`` holds the number for templates.
"""

import tomllib
from pathlib import Path
from typing import Any

_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def on_config(config: Any, **kwargs: object) -> Any:
    """Append the project version to the site name."""
    version = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    config["site_name"] = f"{config['site_name']} {version}"
    config["extra"]["version"] = version
    return config
