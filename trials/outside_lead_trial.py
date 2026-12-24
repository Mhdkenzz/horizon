"""One small real chat each led by Claude Code and by Hermes, in throwaway folders. Never merge this.

usage: python trials/outside_lead_trial.py OUT_DIR [--leads claude-code,hermes]
kenz allowed one small test with each (2026-12-24). Set TMPDIR to a folder on a fast disk.
"""
import argparse, json, os, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(HORIZON_GOAL_MAX_USAGE="100", HORIZON_SKILL_TESTS="0", HORIZON_WORKER_MINUTES="6", HORIZON_AUTO_RESUME="0")
from fastapi.testclient import TestClient

from horizon import leads as lead_work
from horizon.api import create_app

lead_work.MAX_LEAD_TURNS, lead_work.MAX_STARTS = 3, 3  # Bounds what a run that goes wrong can use.
parser = argparse.ArgumentParser()
parser.add_argument("output")
parser.add_argument("--leads", default="claude-code,hermes")
args = parser.parse_args()
out = Path(args.output)
out.mkdir(parents=True, exist_ok=True)
OTHER = {"claude-code": "hermes", "hermes": "claude-code"}
results = []
for leader in args.leads.split(","):
    with tempfile.TemporaryDirectory(prefix="outside-lead-", ignore_cleanup_errors=True) as base:
        app = create_app(Path(base) / "trial.sqlite3", Path(base) / "chat")
        with TestClient(app, base_url="http://127.0.0.1") as client:
            store, leads, began = app.state.runtime.store, app.state.runtime.leads, time.monotonic()
            chat = client.post("/api/conversations", json={}).json()["conversation"]["id"]
            client.put(f"/api/conversations/{chat}/lead", json={"enabled": True, "leader": leader}).raise_for_status()
            response = client.post(f"/api/conversations/{chat}/runs", json={
                "provider": "codex", "model": "gpt-6-luna",
                "content": f"Start two threads side by side: a horizon thread that writes a two-line poem about the sea into sea.txt, "
                           f"and a {OTHER[leader]} thread that writes a two-line poem about the moon into moon.txt. "
                           "When both are done, tell me both poems."})
            if response.status_code >= 400:
                results.append({"leader": leader, "error": response.text[:600]})
                print(results[-1], flush=True)
                continue
            quiet = 0
            while time.monotonic() - began < 480 and quiet < 6:  # Until nothing runs, waits or has news.
                time.sleep(1)
                latest = store.latest_run(chat)
                lead = leads.lead(chat)
                threads = leads.threads(chat)
                busy = latest["status"] == "running" or lead["again"] or any(
                    item["status"] in ("queued", "working") or not item["told"] for item in threads)
                quiet = 0 if busy else quiet + 1
            runs = [{key: run[key] for key in ("status", "error")} | {
                "tools": [item["data"] for item in store.events(run["id"], kind="worker_activity")]} for run in store.runs(chat)]
            row = {"leader": leader, "seconds": round(time.monotonic() - began), "quiet": quiet >= 6, "lead_runs": runs,
                   "session": bool(leads.lead(chat)["session"]),
                   "threads": [{key: item[key] for key in ("number", "title", "worker", "model", "status", "note", "report")} for item in threads],
                   "chat": [{key: item[key] for key in ("role", "agent", "content")} for item in store.messages(chat)]}
            results.append(row)
            print(json.dumps(row, indent=1)[:6000], flush=True)
            (out / "outside-leads.json").write_text(json.dumps(results, indent=1))
print("TRIAL DONE", flush=True)
