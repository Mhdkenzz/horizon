#!/bin/bash
# usage: user_trial.sh CHECKOUT RESULTS SCENARIO...   Starts its own Horizon on port 8991 with a fresh database and workspace.
set -u
here=$(cd "$(dirname "$0")" && pwd); checkout=$(cd "$1" && pwd); mkdir -p "$2"; out=$(cd "$2" && pwd); shift 2
py="$checkout/.venv/bin/python"; run=$(mktemp -d "${TMPDIR:-/home/kenz/.cache}/horizon-user-trial.XXXX")
"$py" "$here/seed.py" "$run/ws"
# Claude Code and Hermes are left out: they would spend kenz's own allowance.
(cd "$checkout" && exec env HORIZON_PROVIDER=codex HORIZON_CODEX_MODEL=gpt-6-luna HORIZON_CLAUDE_BIN=/nonexistent HORIZON_HERMES_BIN=/nonexistent \
  HORIZON_SKILL_TESTS=0 HORIZON_DB="$run/state/dev.sqlite3" HORIZON_WORKSPACE="$run/ws" PYTHONPATH="$checkout" \
  "$py" -c "from horizon.__main__ import serve; serve(${PORT:-8991})" > "$out/server.log" 2>&1) &
server=$!
trap 'kill $server; wait $server 2>/dev/null' EXIT
for _ in $(seq 60); do curl -s "http://127.0.0.1:${PORT:-8991}/api/config" > /dev/null && break; sleep 1; done
BASE="http://127.0.0.1:${PORT:-8991}" WORKSPACE="$run/ws" CHROME="${CHROME:-/usr/bin/brave-browser}" "$py" "$here/drive.py" "$out" "$@" 2>&1 | tee "$out/log.txt"
curl -s "http://127.0.0.1:${PORT:-8991}/api/memories" > "$out/memories.json"
grep -vE '" (200|304|204)' "$out/server.log" > "$out/server-problems.log"; rm "$out/server.log"; echo "data: $run"
