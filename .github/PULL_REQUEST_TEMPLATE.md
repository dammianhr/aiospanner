## What and why

<!-- What does this change, and why? Link the issue it closes, for example "Closes #123". -->

## Checklist

- [ ] The pull request targets `develop`.
- [ ] A behavior change has a test that fails without it.
- [ ] `CHANGELOG.md` has an entry under `Unreleased`.
- [ ] A change users can see updates the matching page in `docs/`, and `uv run zensical build --strict` passes.
- [ ] Public functions and classes have Google-style docstrings and type hints.
- [ ] `uv run ruff check`, `uv run ruff format --check`, `uv run mypy` and the tests pass, the integration tests against the emulator included.
