"""One small real thread each with Claude Code and Hermes, in throwaway folders, started from a lead chat on Codex.

usage: python trials/worker_trial.py OUT_DIR [--workers claude-code,hermes]
kenz allowed one small run with each (2026-12-24). Set TMPDIR to a folder on a fast disk.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(HORIZON_GOAL_MAX_USAGE="100", HORIZON_SKILL_TESTS="0", HORIZON_WORKER_MINUTES="8")
from fastapi.testclient import TestClient

from horizon.api import create_app

parser = argparse.ArgumentParser()
parser.add_argument("output")
parser.add_argument("--workers", default="claude-code,hermes")
args = parser.parse_args()
out = Path(args.output)
out.mkdir(parents=True, exist_ok=True)
print("programs:", {name: shutil.which(name) for name in ("claude", "hermes", "bwrap", "socat")}, flush=True)
results = []
with tempfile.TemporaryDirectory(prefix="worker-trial-") as base:
    root = Path(base)
    repo = root / "calc"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "test_calc.py").write_text("import unittest\nimport calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
                                       "        self.assertEqual(calc.add(2, 3), 5)\n")
    for command in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "first"]):
        subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True)
    app = create_app(root / "trial.sqlite3", root / "chat")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        store = app.state.runtime.store
        client.post("/api/repositories", json={"path": str(repo)}).raise_for_status()
        lead = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True}).raise_for_status()
        client.put(f"/api/conversations/{lead}/model", json={"provider": "codex", "model": "gpt-6-luna"})  # Not there: the lead uses the default.
        for worker in args.workers.split(","):
            began = time.monotonic()
            response = client.post(f"/api/conversations/{lead}/threads", json={
                "task": "The test in this small repository fails. Fix the code, not the test. Keep it short.",
                "title": f"Fix add with {worker}", "worker": worker, "repository": "calc"})
            if response.status_code >= 400:
                results.append({"worker": worker, "error": response.text[:500]})
                print(results[-1], flush=True)
                continue
            ident = response.json()["thread"]["id"]
            while time.monotonic() - began < 540:
                time.sleep(1)
                thread = store and app.state.runtime.leads.thread(ident)
                if thread["status"] not in ("queued", "working"):
                    break
                if thread["status"] == "queued" and time.monotonic() - began > 60:
                    break  # It waits for a limit; the note says which.
            thread = app.state.runtime.leads.thread(ident)
            run = store.latest_run(thread["conversation_id"])
            events = [{"kind": item["kind"], "data": item["data"]} for item in store.events(run["id"])] if run else []
            row = {"worker": worker, "status": thread["status"], "note": thread["note"], "report": thread["report"],
                   "session": bool(thread["session"]), "seconds": round(time.monotonic() - began),
                   "error": run and run["error"], "diff": app.state.runtime.workspaces.review(thread["task_id"])["diff"],
                   "activity": [item["data"] for item in events if item["kind"] == "worker_activity"]}
            results.append(row)
            print(json.dumps(row, indent=1)[:3000], flush=True)
        time.sleep(20)  # The lead sums up.
        board = client.get("/api/leads").json()
        (out / "workers.json").write_text(json.dumps({"results": results, "workers": board["workers"],
            "lead": [{key: item[key] for key in ("role", "content")} for item in store.messages(lead)]}, indent=1))
        print("workers:", board["workers"], "\nWORKERS DONE", flush=True)
