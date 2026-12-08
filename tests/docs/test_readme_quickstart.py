"""The README quick start is the tested script ``docs_src/index/quickstart.py``."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_GUARD = 'if __name__ == "__main__":\n    asyncio.run(main())\n'


def test_readme_quickstart_matches_the_tested_script() -> None:
    readme = (ROOT / "README.md").read_text()
    block = re.search(r"```python\n(.*?)```", readme, re.DOTALL)
    assert block is not None, "the README has no Python code block"
    script = (ROOT / "docs_src" / "index" / "quickstart.py").read_text()
    assert script.endswith(_GUARD), "quickstart.py no longer ends with the main guard"

    # The README runs the script with `python quickstart.py`, so it calls main() directly.
    expected = script.removesuffix(_GUARD) + "asyncio.run(main())\n"
    assert block.group(1) == expected
