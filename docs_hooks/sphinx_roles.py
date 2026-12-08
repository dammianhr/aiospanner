"""Render the Sphinx roles used in docstrings as plain inline code.

Docstrings in ``src/aiospanner`` reference names as ``:class:`Database``` or
``:func:`~aiospanner.sqlalchemy.run_transaction```, which mkdocstrings would
print literally. This hook turns them into ``<code>`` elements, keeping only
the last component of a name written with a leading ``~``, as Sphinx does.
"""

import re

_ROLE = re.compile(r":(?:meth|class|func|attr|exc|mod|data|obj):<code>(~?)([^<]+)</code>")


def _replace(match: re.Match[str]) -> str:
    tilde, name = match.groups()
    if tilde:
        name = name.rsplit(".", 1)[-1]
    return f"<code>{name}</code>"


def on_page_content(html: str, **kwargs: object) -> str:
    """Rewrite Sphinx roles in a rendered page."""
    return _ROLE.sub(_replace, html)
