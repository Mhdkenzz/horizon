"""How often does Luna, as a thread's worker, really write the file it is asked for? Never merge this.

usage: python trials/write_trial.py OUT.json [--runs 10] [--parallel 3]   (TMPDIR on a fast disk; run it from two checkouts to compare)
"""
import argparse, json, os, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(os.environ.get("HORIZON_CHECKOUT", Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(ROOT))
os.environ.update(HORIZON_GOAL_MAX_USAGE="100", HORIZON_SKILL_TESTS="0", HORIZON_CLAUDE_BIN="/nonexistent", HORIZON_HERMES_BIN="/nonexistent")
from fastapi.testclient import TestClient
from horizon.api import create_app

parser = argparse.ArgumentParser()
parser.add_argument("output"); parser.add_argument("--runs", type=int, default=10); parser.add_argument("--parallel", type=int, default=3)
args = parser.parse_args()
TASKS = [("sea.txt", "Write an original two-line poem about the sea into sea.txt. Done means that sea.txt exists with exactly two nonempty lines. Report the exact two lines."),
         ("facts.md", "Create facts.md in your working folder with three short facts about tides, one per line. Check the file afterwards and report its content.")]


def attempt(number, base):
    name, task = TASKS[number % 2]
    root = Path(tempfile.mkdtemp(dir=base))
    app = create_app(root / "t.sqlite3", root / "chat")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        lead = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True}).raise_for_status()
        app.state.runtime.ledger.set_conversation_model(lead, {"provider": "codex", "model": "gpt-6-luna"})
        response = client.post(f"/api/conversations/{lead}/threads", json={"task": task, "worker": "horizon"})
        if response.status_code >= 400:
            return {"error": response.text[:300]}
        ident, began = response.json()["thread"]["id"], time.monotonic()
        while time.monotonic() - began < 240:
            time.sleep(1)
            thread = app.state.runtime.leads.thread(ident)
            if thread["status"] not in ("queued", "working"):
                break
        app.state.runtime.leads._write("UPDATE lead_chats SET enabled=0")
        return {"task": name, "wrote": any(path.name == name for path in (root / "chat").rglob("*")), "status": thread["status"],
                "seconds": round(time.monotonic() - began), "report": (thread["report"] or thread["note"] or "")[:600]}


with tempfile.TemporaryDirectory(prefix="write-trial-", ignore_cleanup_errors=True) as base, ThreadPoolExecutor(args.parallel) as pool:
    rows = list(pool.map(lambda number: attempt(number, base), range(args.runs)))
Path(args.output).write_text(json.dumps(rows, indent=1))
print(ROOT, "wrote the file:", sum(bool(row.get("wrote")) for row in rows), "of", len(rows), flush=True)
for row in rows:
    if not row.get("wrote"):
        print(json.dumps(row), flush=True)
