"""Make the inputs for PR 56's real-model test: tasks without budgets of their own, and one profile file per arm.

usage: keep_going_suite.py OUT_DIR TASK [TASK ...]
Then run each arm with run_capped.py OUT_DIR/ARM OUT_DIR/suite.json codex:gpt-6-luna 2 80, with
HORIZON_MODEL_PROFILES=OUT_DIR/profiles-off.json (budgets never grow) or profiles-on.json (they grow twice)."""
import json
import sys
from pathlib import Path

from horizon.evaluation import load_suite, validate_suite

out, names = Path(sys.argv[1]), sys.argv[2:]
out.mkdir(parents=True, exist_ok=True)
suite = load_suite("hard")
tasks = [{key: value for key, value in task.items() if key != "budgets"} for task in suite["tasks"] if task["name"] in names]
if len(tasks) != len(set(names)):
    raise SystemExit("Unknown task name")
(out / "suite.json").write_text(json.dumps(validate_suite({**suite, "name": "hard-no-budgets", "tasks": tasks}), indent=1))
for arm, extensions in (("off", 0), ("on", 2)):
    (out / f"profiles-{arm}.json").write_text(json.dumps([{"provider": "codex", "extensions": extensions}]))
print(f"{len(tasks)} tasks in {out / 'suite.json'}")
