#!/usr/bin/env bash
# Verification gate: what must be green before a change counts as done. Run it by hand or let the Stop hook
# (.claude/hooks/on-stop.sh) run it when Claude finishes a turn. Prints a short list of failures; exits non-zero on any.
#
# It runs the commands of AGENTS.md ("Commands") that need no Spanner emulator: lint, format check, mypy, the unit tests and the
# docs build. It leaves out the emulator tests (tests/integration and tests/docs: they need `docker compose -f docker/compose.yml up -d`
# and SPANNER_EMULATOR_HOST) and every test marked `cloud` (a real instance: only with a maintainer's explicit confirmation).
set -u
cd "$(dirname "$0")/.." || exit 2

if ! command -v uv >/dev/null 2>&1; then
  echo "check.sh: uv is not on PATH (https://docs.astral.sh/uv/)" >&2
  exit 2
fi

out=$(mktemp) || exit 2
trap 'rm -f "$out"' EXIT
failed=()

# The few lines of $out that say what broke; the tail if none match.
summarize() {
  local hits
  hits=$(grep -E '^[^ ]+\.(py|md):[0-9]+(:[0-9]+)?:|^(FAILED|ERROR) |^E  |^Would reformat|^(ERROR|WARNING) ' "$out" | head -n 25)
  [ -n "$hits" ] || hits=$(tail -n 15 "$out")
  sed 's/^/     /' <<<"$hits"
}

step() { # step <label> <command...>
  local label=$1
  shift
  if "$@" >"$out" 2>&1; then
    echo "ok   $label"
  else
    echo "FAIL $label"
    failed+=("$label")
    summarize
  fi
}

step "uv run ruff check" uv run ruff check
step "uv run ruff format --check" uv run ruff format --check
step "uv run mypy" uv run mypy
step "uv run pytest tests/unit" uv run pytest tests/unit -q
step "uv run zensical build --strict" uv run zensical build --strict

if [ "${#failed[@]}" -gt 0 ]; then
  echo "check.sh: ${#failed[@]} step(s) failed: ${failed[*]}" >&2
  exit 1
fi
echo "check.sh: all green"
