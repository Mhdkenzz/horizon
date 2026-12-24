#!/usr/bin/env bash
# PR 56's real-model test: budget growth off and on, taking turns. Starting it again skips finished attempts.
# usage: keep_going_run.sh WORKTREE OUT_DIR SCRIPTS_DIR   (after keep_going_suite.py OUT_DIR TASK ...)
set -u
cd "$1" || exit 1
for n in 1 2; do
  for arm in off on; do
    mkdir -p "$2/$arm"
    HORIZON_MODEL_PROFILES="$2/profiles-$arm.json" .venv/bin/python "$3/run_capped_weekly.py" \
      "$2/$arm" "$2/suite.json" codex:gpt-6-luna "$n" 80
    code=$?
    [ "$code" -eq 3 ] && { echo "Stopped at the weekly cap" | tee -a "$2/progress.txt"; exit 0; }
    [ "$code" -ne 0 ] && exit "$code"
  done
done
echo "ALL DONE" | tee -a "$2/progress.txt"
