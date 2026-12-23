# REVIEW.md

Guide for whoever reviews a change to this repository, person or agent. It complements [AGENTS.md](AGENTS.md) and does not repeat it.

## What to look for
Only what ruff, mypy and the tests do not see:
- An import that breaks a rule of AGENTS.md: `AsyncClient` or `google.cloud.spanner_v1._async` outside `backends/native.py`, `google.cloud.spanner_dbapi`
  or `sqlalchemy-spanner` anywhere, or an optional extra imported by a core module.
- A value interpolated into SQL instead of bound as a parameter, or an identifier that skips the dialect's identifier preparer.
- A behavior change without its test, its `CHANGELOG.md` entry under `Unreleased` or the matching page in `docs/`.
- A public API change that is not visible in the signature (a default, an exception, a retry or transaction behavior) and has no docstring `Raises:` or docs note.
- A test marked `cloud` that could run without `--run-cloud`, or credentials, project or instance names in code, docs or examples.

## What not to comment on
Formatting and typing that `ruff` and `mypy --strict` accept; wording of docs; design preferences with no concrete failure behind them.

## How to report
- A finding is a failure you can show: cite `file:line` and the path that triggers it. Without evidence, do not report it.
- At most 5 minor remarks (nits) per review; if there are more, keep the 5 that matter most and do not list the rest.
- A security problem (injection, a leaked credential, a cloud test that runs by default) goes first and does not count toward that cap.
- If there is nothing to report, say so in one line.
