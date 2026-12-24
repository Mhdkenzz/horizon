#!/usr/bin/env bash
# PR 56's real-model test: budget growth off and on, side by side so both meet the same laptop load. The tasks are
# split in two halves, so four attempts run at a time. Starting it again skips finished attempts. It exits with an
# error, so systemd tries again, until all are there.
# usage: keep_going_run.sh WORKTREE OUT_DIR SCRIPTS_DIR [REPEAT] [CAP_PERCENT]
# kenz lifted the usage cap for these tests on 2026-12-24, so the default cap never stops a run.
set -u
cd "$1" || exit 1
out=$2 scripts=$3 repeat=${4:-4} cap=${5:-1000}
say() { echo "$(date '+%m-%d %H:%M:%S') $*" | tee -a "$out/progress.txt"; }
tasks=$(.venv/bin/python - "$out" <<'P'
import json, sys
from pathlib import Path
out = Path(sys.argv[1])
suite = json.loads((out / "suite.json").read_text())
for half in (0, 1):
    (out / f"suite-{half}.json").write_text(json.dumps({**suite, "tasks": suite["tasks"][half::2]}))
print(len(suite["tasks"]))
P
) || exit 1
pids=()
for arm in off on; do
  for half in 0 1; do
    mkdir -p "$out/$arm/$half"
    HORIZON_MODEL_PROFILES="$out/profiles-$arm.json" .venv/bin/python "$scripts/run_capped_weekly.py" \
      "$out/$arm/$half" "$out/suite-$half.json" codex:gpt-6-luna "$repeat" "$cap" &
    pids+=($!)
  done
done
capped=0
for pid in "${pids[@]}"; do wait "$pid"; [ $? -eq 3 ] && capped=1; done
if [ "$capped" -eq 1 ]; then say "STOPPED at the weekly cap"; exit 0; fi
have=$(find "$out"/{off,on}/{0,1}/attempts -name '*.json' | wc -l)
want=$((2 * repeat * tasks))
if [ "$have" -lt "$want" ]; then
  if [ "$(find "$out"/{off,on}/{0,1} -maxdepth 1 -name 'outage-*.json' | wc -l)" -ge 16 ]; then
    say "STOPPED: too many outages or the Codex limit is reached, with $have of $want attempts saved"; exit 0
  fi
  say "$have of $want attempts; trying again"; exit 1
fi
say "ALL DONE"
