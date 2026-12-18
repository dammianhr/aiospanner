#!/usr/bin/env bash
# Stop hook: when Claude finishes a turn, run scripts/check.sh. A red check exits 2, which hands the failure list back
# to Claude as the reason to keep working; green exits 0 and lets the turn end.
#
# - Cloud sessions (CLAUDE_CODE_REMOTE set) exit at once: CI covers them.
# - At most MAX_BLOCKS blocks per turn, counted per session_id in a state dir outside /tmp. stop_hook_active (true when
#   this very hook already sent Claude back to work) separates a retry from a new turn: a new turn resets the counter,
#   and a retry we cannot count (no counter file) is let through so the hook can never loop.
# - A tree identical to the last green run (HEAD, diff and untracked files) is not checked again: read-only turns stay free.
# Test it: pipe {"session_id":"x","stop_hook_active":false} into it (see .claude/skills/verify/SKILL.md).
set -u
[ -n "${CLAUDE_CODE_REMOTE:-}" ] && exit 0

MAX_BLOCKS=3
CHECK_TIMEOUT=${CHECK_TIMEOUT:-240} # seconds; the hook's own timeout in settings.json is longer

root=${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null)} || exit 0
cd "$root" || exit 0
[ -x scripts/check.sh ] || exit 0
if ! command -v jq >/dev/null 2>&1; then
  echo "on-stop: jq is not installed, so scripts/check.sh was not run." >&2
  exit 0
fi

input=$(cat)
session_id=$(jq -r '.session_id // empty' <<<"$input" 2>/dev/null)
active=$(jq -r '.stop_hook_active // false' <<<"$input" 2>/dev/null)
sid=${session_id//[^A-Za-z0-9_-]/_}
sid=${sid:-nosession}

state="${XDG_STATE_HOME:-$HOME/.local/state}/claude-stop-hook/$(basename "$root")"
mkdir -p "$state" 2>/dev/null
counter="$state/$sid.blocks"
stamp="$state/last-green"

if [ "$active" != "true" ]; then
  rm -f "$counter" # a stop this hook did not cause is a new turn
elif [ ! -f "$counter" ]; then
  exit 0 # a retry we cannot count: do not risk a loop
fi
blocks=$(cat "$counter" 2>/dev/null || echo 0)
if [ "$blocks" -ge "$MAX_BLOCKS" ]; then
  echo "on-stop: scripts/check.sh still fails after $MAX_BLOCKS retries; leaving it for the person to look at." >&2
  rm -f "$counter"
  exit 0
fi

fingerprint() {
  {
    git rev-parse HEAD
    git diff HEAD --binary
    git ls-files -o --exclude-standard -z | xargs -0 -r sha256sum
  } 2>/dev/null | sha256sum | cut -d' ' -f1
}
fp=$(fingerprint)
if [ "$(cat "$stamp" 2>/dev/null)" = "$fp" ]; then
  rm -f "$counter"
  exit 0
fi

timeout --kill-after=10 "$CHECK_TIMEOUT" scripts/check.sh >&2
rc=$?
if [ "$rc" -eq 0 ]; then
  rm -f "$counter"
  printf '%s\n' "$fp" >"$stamp"
  exit 0
fi

blocks=$((blocks + 1))
printf '%s\n' "$blocks" >"$counter"
[ "$rc" -eq 124 ] && echo "on-stop: scripts/check.sh took longer than ${CHECK_TIMEOUT}s and was stopped." >&2
echo "on-stop: scripts/check.sh failed (block $blocks of $MAX_BLOCKS). Fix what is listed above, without weakening or deleting tests, then finish again." >&2
exit 2
