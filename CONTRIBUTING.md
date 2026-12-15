# Contributing

Thank you for helping. To propose a change, open an issue for anything larger than a fix so that we can agree on the approach, fork the repository, make a branch, and open a pull request against `develop` once the checks in [Commands](#commands) pass. Report a vulnerability as [SECURITY.md](SECURITY.md) describes, not in a public issue.

By submitting a contribution you license it under the Apache License 2.0 of this project, as section 5 of that license says. Everyone interacting with the project follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Report an issue

Search the open and closed issues first. Use the bug report form for something that does not work as the documentation says: it asks for the versions, the backend, the dialect of the database and the smallest code that shows the problem. Use the feature request form for a new capability, and describe the job you want to do before the API you imagine. Use the question form when you do not know how to do something, after you have read the documentation. Test against the Spanner emulator when you can, and never paste credentials or real data.

## Open a pull request

- One change per pull request, small enough to review. Open an issue first for anything that adds public API or changes behavior.
- Fill in the pull request template. It repeats the [change checklist](#change-checklist): a test, a `CHANGELOG.md` entry and the docs page.
- The CI checks must pass: lint, types, the tests on Python 3.11 and 3.14 and the docs build. The pushes to `develop` and `main`, and the pull requests into `main`, also test 3.12 and 3.13, so a failure that only one of those versions shows can appear after the merge.
- Expect review comments. Push follow-up commits to the same branch.

## Set up

You need [uv](https://docs.astral.sh/uv/) and Docker. All commands run from the repository root.

```bash
uv sync --all-extras
```

That creates `.venv` with every extra and the development tools. `uv.lock` is resolved for Python 3.11.5 and later, because the tools that build the docs need it, so use 3.11.5 or later for the development environment. The library itself supports Python 3.11.0 and later.

## Commands

| Task | Command |
|---|---|
| Lint | `uv run ruff check` |
| Check formatting | `uv run ruff format --check` |
| Type check | `uv run mypy` |
| Unit tests | `uv run pytest tests/unit` |
| Start the Spanner emulator | `docker compose -f docker/compose.yml up -d` |
| All tests | `SPANNER_EMULATOR_HOST=localhost:9010 uv run pytest` |
| Build the docs | `uv run zensical build --strict` |
| Preview the docs | `uv run zensical serve` |

CI runs the same checks, with the tests on Python 3.11 and 3.14 in a pull request into `develop` and on 3.11 to 3.14 everywhere else, and a coverage floor of 90% on each version:

```bash
SPANNER_EMULATOR_HOST=localhost:9010 uv run pytest --cov --cov-report=term --cov-fail-under=90
```

## Tests

- `tests/unit` needs no emulator. It covers compilation, value conversion, error mapping, and the backends and the DB-API through fakes.
- `tests/integration` needs the emulator and is skipped when `SPANNER_EMULATOR_HOST` is unset. The tests run against both backends through `db` and `engine` fixtures defined in each test module, and each test gets its own database.
- `tests/docs` imports every example in `docs_src/` and, with the emulator, runs each one on both backends. It also runs `examples/fastapi/app.py` and `examples/alembic`. The tests of `aiospanner.fastapi` are `tests/unit/test_fastapi_unit.py` and `tests/integration/test_fastapi_integration.py`.
- Tests marked `cloud` need a real Spanner instance and run only with `--run-cloud`. They create databases in the instance named by `AIOSPANNER_CLOUD_INSTANCE` (`projects/<project>/instances/<instance>`), which costs money, so use a project of your own and an instance meant for tests. Contributors do not need to run them: say in the pull request if your change calls for it.

Three things to know about the emulator:

- When two read-write transactions conflict, it aborts one of them at random: sometimes the one holding the lock, sometimes the one asking for it. A test of a conflict must accept either outcome.
- It reports an aborted batch DML statement as an RPC error. Spanner reports it in the response body. Code paths that depend on that difference need a unit test with a fake.
- It allows 100 databases per instance. A fixture that creates a database for every test drops it in its teardown with `await spanner_database_factory.drop(path)`, as `spanner_database_path` does; otherwise a full run fails with `429 Too many databases for instance` once it passes 100 tests.

Test files need unique names across `tests/unit` and `tests/integration`: pytest imports them by base name.

## Change checklist

- A behavior change comes with a test that fails without it, and an entry in `CHANGELOG.md` under `Unreleased`.
- A change that users can see updates the matching page in `docs/`. Put examples longer than a few lines in `docs_src/` as a complete script with `async def main()` that reads `DATABASE_URL`, and include it in the page with `--8<-- "<section>/<file>.py"`.
- Public functions and classes have Google-style docstrings and full type hints.
- A dependency change edits `pyproject.toml` and `uv.lock` together, with `uv lock`.
- Read the invariants in [ARCHITECTURE.md](ARCHITECTURE.md) before moving code between layers.

## Write the docs

The tutorial and the guides follow one style, taken from the structure of the FastAPI documentation.

- **Voice.** Write to "you", in the present tense, in short sentences. Show the result first and explain it after. Headings name an action in the imperative (`Create rows`), not a topic.
- **Terms.** Where a term first appears, give its meaning in place with `<dfn title="...">term</dfn>`; the [glossary](docs/reference/glossary.md) holds the rest.
- **Anchors.** Every heading of `docs/learn/`, `docs/tutorial/`, `docs/advanced/`, `docs/how-to/` and `docs/reference/` has an explicit anchor, `## Create rows { #create-rows }`. Keep the anchor when you reword the heading, so links to it do not break. `tests/docs/test_docs_style.py` checks it.
- **Tutorial pages.** One sentence says what the page does, then the complete script from `docs_src/`, then `Run it`, the sections, a `Recap` list and a `Next:` link.
- **Boxes.** Use the `!!!` syntax, and at most two to a page. `note` is a fact worth knowing, `tip` a shortcut, `check` what the library did for you, `warning` what loses data or fails. `??? info`, collapsed, holds technical detail that only some readers need.

## Branches and releases

This section is for maintainers. Two branches live for good, and neither takes direct pushes: changes arrive in pull requests whose checks pass.

- `develop` is where work is integrated. Pull requests target it: check the base branch when you open one, since GitHub may offer `main`. Every push to it runs the CI jobs, and when they pass builds a development version, `X.Y.Z.dev<timestamp>` (`X.Y.Z` comes from `version` in `pyproject.toml`), and uploads it to TestPyPI.
- `main` is released code. Only `develop` merges into it (the `Branch flow` check fails for any other branch), with a merge commit, never a squash, so that both branches keep the same history. A push to `main` publishes to PyPI, and then the documentation site, only when it is a release: `version` in `pyproject.toml` has a dated heading in `CHANGELOG.md` (`## [X.Y.Z] - YYYY-MM-DD`) and the tag `vX.Y.Z` does not exist. A push that is not a release, such as a documentation change or a `version` bumped while its entries are still under `Unreleased`, publishes nothing, the site included.

To release:

1. In a pull request into `develop`, check that `version` is the final `X.Y.Z` (between releases it already holds the next one), move the `Unreleased` entries of `CHANGELOG.md` under a `[X.Y.Z] - date` heading, and update the compare links at the end of the file: `[Unreleased]` compares `vX.Y.Z...HEAD` and `[X.Y.Z]` compares the previous tag with `vX.Y.Z`.
2. Open a pull request from `develop` into `main` with the release template (add `?template=release.md` to the URL of the new pull request) and merge it with a merge commit. This is the release: do not merge it until you want the version published.
3. The `Publish` workflow runs the CI jobs and builds the package, then waits for you to approve the `pypi` environment in the run. After the upload to PyPI it creates the tag `vX.Y.Z` on the merge commit and a GitHub release with the changelog section as its notes. If the tag step fails, re-run the failed job: the upload is not repeated.
4. In a pull request into `develop`, set `version` to the next release, for example `X.Y+1.0`, and run `uv lock`. Development builds take the release part of `version`, so until this step they would be numbered below the release just published. The next push to `main` does not release it, because its changelog section does not exist yet.

A fix for a released version goes through `develop` like any change.

Configure a trusted publisher once in TestPyPI and once in PyPI: project `aiospanner`, owner and repository of this repository, workflow `publish.yml`, and environment `testpypi` or `pypi`.

The documentation site is published by `docs.yml`, which `publish.yml` calls after a release, so it documents the latest release and no other push changes it (`workflow_dispatch` on `main` publishes it again by hand). GitHub Pages serves one site per repository, so `develop` has no site of its own: the `Docs build` check of a pull request tells you that the docs build, and `uv run zensical serve` shows them. The site is built with [Zensical](https://zensical.org/), which reads `mkdocs.yml`; it runs no MkDocs hooks, so the Sphinx roles in docstrings are rewritten by the Griffe extension `docs_ext/sphinx_roles.py` and the version in the site name is the latest release tag, passed in the `DOCS_SITE_NAME` variable that `docs.yml` sets. The edit links of the site open the files on `develop` (`edit_uri` in `mkdocs.yml`), because pull requests target `develop`.

Search and social metadata:

- A page of the guides starts with front matter: `description`, one or two sentences that say what the page does for someone who searches for it (about 160 characters), and, when the page has a label in `nav`, a `title` that names the task in the words a user would search for, such as "Vector search on Cloud Spanner with Python". Without them the page repeats the description of the site and takes its H1 as the title.
- `overrides/main.html` builds the `<title>` without the version, the Open Graph and Twitter tags, and the schema.org data of the home page. `docs/assets/brand/social-card.png` is the image of those tags; `docs_ext/social-card.html` is its source, and its first lines give the command that renders it again.
- `docs/robots.txt` points crawlers to the sitemap.

## Git

- Branches are named `<type>/<short-description>`, for example `fix/commit-retry`. Never push to `develop` or `main`; open a pull request against `develop` from your fork or from a branch.
- Commit messages are in English, in the imperative mood: a summary of at most 50 characters, then optional bullets.
- Commits, pull requests and docs carry no attribution footers and do not mention AI tools.
