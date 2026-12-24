#!/usr/bin/env bash
# PR 56's real-model test: budget growth off and on, side by side so both meet the same laptop load.
# Starting it again skips finished attempts. It exits with an error, so systemd tries again, until all are there.
# usage: keep_going_run.sh WORKTREE OUT_DIR SCRIPTS_DIR [REPEAT] [CAP_PERCENT]
set -u
cd "$1" || exit 1
out=$2 scripts=$3 repeat=${4:-2} cap=${5:-75}
say() { echo "$(date '+%m-%d %H:%M:%S') $*" | tee -a "$out/progress.txt"; }
arm() {
  mkdir -p "$out/$1"
  HORIZON_MODEL_PROFILES="$out/profiles-$1.json" .venv/bin/python "$scripts/run_capped_weekly.py" \
    "$out/$1" "$out/suite.json" codex:gpt-6-luna "$repeat" "$cap"
}
arm off & off=$!
arm on & on=$!
wait "$off"; a=$?
wait "$on"; b=$?
if [ "$a" -eq 3 ] || [ "$b" -eq 3 ]; then say "STOPPED at the weekly cap"; exit 0; fi
want=$((repeat * $(.venv/bin/python -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["tasks"]))' "$out/suite.json")))
for name in off on; do
  have=$(ls "$out/$name/attempts" 2>/dev/null | wc -l)
  if [ "$have" -lt "$want" ]; then
    if [ "$(ls "$out"/{off,on}/outage-*.json 2>/dev/null | wc -l)" -ge 12 ]; then say "STOPPED: too many outages"; exit 0; fi
    say "$name has $have of $want attempts; trying again"; exit 1
  fi
done
say "ALL DONE"
