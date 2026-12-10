"""Render the Sphinx roles used in docstrings as plain inline code.

Docstrings in ``src/aiospanner`` reference names as ``:class:`Database``` or
``:func:`~aiospanner.sqlalchemy.run_transaction```, which mkdocstrings would
print literally. This Griffe extension turns them into Markdown inline code,
keeping only the last component of a name written with a leading ``~``, as
Sphinx does. mkdocs.yml loads it under the Python handler of mkdocstrings.
"""

from __future__ import annotations

import re
from typing import Any

import griffe

_ROLE = re.compile(r":(?:meth|class|func|attr|exc|mod|data|obj):`(~?)([^`]+)`")


def _replace(match: re.Match[str]) -> str:
    tilde, name = match.groups()
    if tilde:
        name = name.rsplit(".", 1)[-1]
    return f"`{name}`"


class SphinxRoles(griffe.Extension):
    """Rewrite Sphinx roles in the docstring of every object."""

    def on_instance(self, *, obj: griffe.Object | griffe.Alias, **kwargs: Any) -> None:
        """Replace the roles of ``obj``'s docstring, if it has one.

        Args:
            obj: The object Griffe has just created.
            **kwargs: Other arguments Griffe passes; unused.
        """
        if obj.is_alias or obj.docstring is None:
            return
        obj.docstring.value = _ROLE.sub(_replace, obj.docstring.value)
