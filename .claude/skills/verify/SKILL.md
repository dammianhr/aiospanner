---
name: verify
description: Check that a change to aiospanner is done (scripts/check.sh, and the emulator tests before opening a pull request) and how to test the Stop hook. Use when closing a task, before committing, or when the Stop hook returned a failure.
---

# Verify a change

1. `scripts/check.sh` (about 25 seconds): `uv run ruff check`, `uv run ruff format --check`, `uv run mypy`, `uv run pytest tests/unit` and
   `uv run zensical build --strict`, the commands of AGENTS.md. It prints a short list of failures. The Stop hook
   (`.claude/hooks/on-stop.sh`) runs it when a turn ends. It needs `uv` on `PATH`.
2. It leaves out what needs a Spanner emulator or a real instance. Before opening a pull request, run the whole suite against the emulator:
   `docker compose -f docker/compose.yml up -d`, then `SPANNER_EMULATOR_HOST=localhost:9010 uv run pytest`. Tests marked `cloud` need a real
   instance and run only with a maintainer's explicit confirmation: never start them on your own.
3. A behavior change also needs its test, a `CHANGELOG.md` entry under `Unreleased` and the matching page in `docs/` (AGENTS.md, "Rules").

## If the Stop hook returns a failure (exit 2)

Fix the cause the list names. Do not delete or weaken a test to make it pass. After 3 blocks in a row the hook lets the turn end and leaves the
failure to the person: say what is still red and why.

## Test the Stop hook

The hook reads JSON on stdin and keeps its state in `~/.local/state/claude-stop-hook/` (a counter per `session_id` and the fingerprint of the
last green tree). With a test `session_id` and a test broken on purpose:

```bash
echo '{"session_id":"trial","stop_hook_active":false}' | CLAUDE_PROJECT_DIR="$PWD" .claude/hooks/on-stop.sh; echo "exit=$?"   # 2 with the test broken, 0 once fixed
```

Revert the break afterwards. `CLAUDE_CODE_REMOTE=1` skips it (cloud sessions).
