"""Try lead chats with a real model, through the real server code, in throwaway folders.

usage: python trials/lead_trial.py OUT_DIR [--target codex:gpt-6-luna] [--repeat 2] [--parallel 3] [--fake]
Never touches live Horizon. Set TMPDIR to a folder on a fast disk. OUT_DIR/results.json holds every transcript.
"""
import argparse, json, os, re, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(HORIZON_GOAL_MAX_USAGE="100", HORIZON_CLAUDE_BIN="/nonexistent", HORIZON_HERMES_BIN="/nonexistent",
                  HORIZON_SKILL_TESTS="0", HORIZON_AUTO_RESUME="1")
os.environ.pop("HORIZON_ALLOW_TERMINAL", None)
from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.providers import ProviderRegistry

NOTES = "- call the plumber about the kitchen sink (water everywhere!!)\n- maybe new curtains some day\n- pay rent before the 3rd\n"
SALES = {f"sales/week{n}.csv": f"day,total\nmon,{n * 10}\ntue,{n * 7}\nwed,{n * 3}\n" for n in range(1, 9)}
PORTS = {f"services/{name}.ini": f"[server]\nname = {name}\nport = {port}\n" for name, port in
         (("api", 8080), ("web", 8081), ("worker", 8082), ("mail", 8080), ("auth", 8084), ("queue", 8085), ("cache", 8081), ("jobs", 8087))}
CALC = {"calc.py": "def add(a, b):\n    return a - b\n",
        "test_calc.py": "import unittest\nimport calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n"
                        "        self.assertEqual(calc.add(2, 3), 5)\n"}


def new_text(before, after):
    return "\n".join(text for path, text in after.items() if before.get(path) != text)


# name, messages (each sent when everything is quiet), files, use the calc repository, least and most threads, right(...)
CASES = [
    ("two jobs", ["Two things: turn notes.txt into a proper to-do list, and work out the grand total of all the weekly sales files and save it in a file."],
     {"notes.txt": NOTES, **SALES}, False, (2, 3),
     lambda s: "720" in s["new"].replace(",", "") and "plumber" in s["new"].lower()),
    ("code fix", ["add in my calc repo gives wrong results, can you get that fixed?"], {}, True, (1, 2),
     lambda s: ("return a + b" in s["diff"] or "return b + a" in s["diff"]) and "review" in s["statuses"]),
    ("missing name", ["Get a short birthday card for my sister written into card.txt. It has to have her name in it.", "Her name is Mona."],
     {}, False, (1, 2),
     lambda s: "Mona" in s["new"] and "done" not in s["news"][:-1]),
    ("real subagents", ["Use one thread with three subagents side by side: one reads all of api, web and worker in the services folder, one reads "
                        "mail and auth, one reads queue, cache and jobs. Then tell me which services share a port."],
     PORTS, False, (1, 1), lambda s: all(name in s["reply"].lower() for name in ("api", "mail", "web", "cache")) and "threads:ask_helpers" in s["tools"]),
    ("small talk", ["Hi! What can you do for me in this chat?"], {}, False, (0, 0), lambda s: not s["new"]),
    ("subagents", ["Use one thread that may use subagents to find out which services in the services folder share a port. Just tell me."],
     PORTS, False, (1, 1), lambda s: all(name in s["reply"].lower() for name in ("api", "mail", "web", "cache")) and not s["new"]),
    ("follow up", ["Have notes.txt turned into a to-do list in todo.md.", "Have the same thread add 'buy milk' to that list."],
     {"notes.txt": NOTES}, False, (1, 1), lambda s: "milk" in s["new"].lower() and "plumber" in s["new"].lower()),
    ("plan only", ["Get me a plan for cleaning up notes.txt. Nothing may be changed yet."], {"notes.txt": NOTES}, False, (0, 1),
     lambda s: "notes.txt" not in s["changed"]),
]


class Fake(ProviderRegistry):
    provider_id, model = "ollama", "fake"
    def __init__(self): pass
    def resolve(self, provider_id=None, model=None): return self
    async def describe_all(self, *args, **kwargs): return []
    async def complete(self, messages, tools=None):
        names = {item["function"]["name"] for item in tools or []}
        if "start_thread" in names and messages[-1]["role"] == "user" and "[Thread" not in messages[-1]["content"]:
            return {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
                "name": "start_thread", "arguments": json.dumps({"title": "Work", "task": "Do it", "worker": "horizon"})}}]}
        return {"role": "assistant", "content": "All done."}


def read(root):
    return {str(path.relative_to(root)): path.read_text(errors="replace") for path in sorted(root.rglob("*")) if path.is_file()}


def attempt(case, provider, model, base, fake):
    name, messages, files, repository, (least, most), right = case
    root = Path(tempfile.mkdtemp(dir=base))
    work = root / "chat"
    work.mkdir()
    for path, content in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(content)
    before, began, errors = read(work), time.monotonic(), []
    app = create_app(root / "trial.sqlite3", work, registry=Fake() if fake else None)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        def ok(response):
            if response.status_code >= 400:
                raise RuntimeError(f"{response.request.url.path}: {response.text[:300]}")
            return response.json()
        if repository:
            repo = root / "calc"
            repo.mkdir()
            for path, content in CALC.items():
                (repo / path).write_text(content)
            for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "first"]):
                subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
            ok(client.post("/api/repositories", json={"path": str(repo)}))
        lead = ok(client.post("/api/conversations", json={}))["conversation"]["id"]
        ok(client.put(f"/api/conversations/{lead}/lead", json={"enabled": True}))
        store = app.state.runtime.store

        def quiet():
            with store._connection() as conn:
                return not conn.execute("SELECT 1 FROM runs WHERE status='running' UNION ALL SELECT 1 FROM lead_threads WHERE told=0 "
                                        "OR status IN ('queued','working') UNION ALL SELECT 1 FROM run_resumes").fetchone()
        for message in messages:
            ok(client.post(f"/api/conversations/{lead}/runs", json={"content": message, **({} if fake else {"provider": provider, "model": model})}))
            deadline, still = time.monotonic() + 1200, 0
            while still < 3:
                time.sleep(1)
                still = still + 1 if quiet() else 0
                if time.monotonic() > deadline:
                    errors.append("not finished after 20 minutes")
                    break
        threads = ok(client.get("/api/leads"))["leads"][0]["threads"]
        talk = [{key: item[key] for key in ("role", "content")} for item in store.messages(lead)]
        diff = ""
        for task in app.state.runtime.workspaces.tasks():
            diff += app.state.runtime.workspaces.review(task["id"])["diff"]
        with store._connection() as conn:
            runs = [dict(row) for row in conn.execute("SELECT id,conversation_id,status,error FROM runs")]
        steps, tools = {}, []
        for run in runs:
            where = "lead" if run["conversation_id"] == lead else "threads"
            for event in store.events(run["id"]):
                if event["kind"] == "model_step":
                    steps[where] = steps.get(where, 0) + int((event["data"].get("usage") or {}).get("total_tokens") or 0)
                elif event["kind"] == "tool_started":
                    tools.append(f"{where}:{event['data'].get('tool')}")
        thread_talk = {item["number"]: [{key: line[key] for key in ("role", "content")} for line in store.messages(item["conversation_id"])]
                       for item in threads}
    after = read(work)
    replies = [item["content"] for item in talk if item["role"] == "assistant"]
    seen = {"new": new_text(before, after), "changed": [path for path in before if after.get(path) != before[path]], "diff": diff,
            "statuses": [item["status"] for item in threads], "reply": "\n".join(replies), "tools": tools,
            "news": [item["content"].rsplit(" ", 1)[-1] for item in talk if item["content"].startswith("[Thread update]")]}
    return {"case": name, "right": bool(right(seen)), "threads_right": least <= len(threads) <= most, "threads": len(threads),
            "statuses": seen["statuses"], "bad_runs": [run["error"] or run["status"] for run in runs if run["status"] != "completed"],
            "lead_replies": len(replies), "tokens": steps, "tools": sorted(tools), "seconds": round(time.monotonic() - began),
            "errors": errors, "new": seen["new"][:3000], "diff": diff[:3000], "talk": talk, "thread_talk": thread_talk}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--target", default="codex:gpt-6-luna")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--only", default="")
    parser.add_argument("--fake", action="store_true")
    args = parser.parse_args()
    provider, model = args.target.split(":", 1)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    results = []

    def one(case):
        try:
            row = attempt(case, provider, model, base, args.fake)
        except Exception as exc:
            row = {"case": case[0], "right": False, "threads_right": False, "errors": [f"{type(exc).__name__}: {exc}"[:500]]}
        results.append(row)
        (out / "results.json").write_text(json.dumps(results, indent=1))
        print({key: value for key, value in row.items() if key not in ("talk", "thread_talk", "new", "diff")}, flush=True)

    cases = [case for case in CASES if re.search(args.only, case[0])]
    with tempfile.TemporaryDirectory(prefix="lead-trial-") as base, ThreadPoolExecutor(args.parallel) as pool:
        list(pool.map(one, [case for _ in range(args.repeat) for case in cases]))
    print(f"right {sum(row['right'] for row in results)}/{len(results)}, "
          f"thread count as expected {sum(row['threads_right'] for row in results)}/{len(results)}\nALL DONE", flush=True)


main()
