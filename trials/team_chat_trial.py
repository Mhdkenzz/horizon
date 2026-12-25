"""One small real trial of the team chat, in throwaway folders. Never merge this.

usage: python trials/team_chat_trial.py OUT_DIR
kenz allowed one small trial (2026-12-25). It stops the talk by itself after MAX_TALK messages or the time limit.
"""
import json, os, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(HORIZON_GOAL_MAX_USAGE="100", HORIZON_SKILL_TESTS="0", HORIZON_WORKER_MINUTES="6", HORIZON_AUTO_RESUME="0",
                  HORIZON_POST_TASK_CHECK="0")
from fastapi.testclient import TestClient

from horizon import api, leads as lead_work

lead_work.MAX_LEAD_TURNS = 3
MAX_TALK, MAX_SECONDS, QUIET_SECONDS = 30, 480, 40
LUNA = {"provider": "codex", "model": "gpt-6-luna"}
out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)


def talk(room):
    return [item for item in room.messages(limit=500) if item["kind"] == "message"]


def settle(app, agents):
    """Wait until every agent has ended and the room has been still for a while. Returns why it stopped."""
    room, began, still, last = app.state.runtime.room, time.monotonic(), time.monotonic(), None
    while True:
        time.sleep(1)
        found = talk(room)
        states = {item["name"]: item["status"] for item in room.agents()}
        now = (len(found), sum(item["waiting"] for item in found), tuple(sorted(states.items())))
        working = any(state in ("working", "queued") for state in states.values()) or len(states) < agents or now[1]
        if now != last or working:
            last, still = now, time.monotonic()
        why = ("quiet" if time.monotonic() - still > QUIET_SECONDS else "TOO MUCH TALK" if len(found) > MAX_TALK else
               "OUT OF TIME" if time.monotonic() - began > MAX_SECONDS else None)
        if why:
            if why != "quiet":
                room.pause(True)
            return {"ended": why, "seconds": round(time.monotonic() - began), "agents": states}


def record(name, app, base, ends):
    room, store = app.state.runtime.room, app.state.runtime.store
    agents = []
    for item in room.agents():
        runs = store.runs(item["conversation_id"])
        agents.append({**{key: item[key] for key in ("name", "worker", "status", "detail")}, "runs": [
            {"status": run["status"], "error": run["error"], "tools": [
                [event["data"].get("tool"), event["data"].get("arguments") or event["data"].get("detail")]
                for kind in ("tool_started", "worker_activity") for event in store.events(run["id"], kind=kind)],
             "tokens": [event["data"].get("usage") for event in store.events(run["id"], kind="model_step")]} for run in runs],
            "chat": [[entry["role"], str(entry["content"])[:1_500]] for entry in store.messages(item["conversation_id"])
                     if entry["role"] in ("user", "assistant")]})
    row = {"scene": name, "ends": ends, "room": [
        {key: item[key] for key in ("created_at", "kind", "sender_name", "target_name", "status", "text", "web", "waiting")}
        for item in room.messages(limit=500)], "agents": agents,
        "files": {str(path.relative_to(base)): path.read_text(errors="replace")[:500]
                  for path in (Path(base) / "chat").rglob("*") if path.is_file() and path.stat().st_size < 5_000}}
    (out / f"{name}.json").write_text(json.dumps(row, indent=1))
    print(f"\n===== {name}: {ends}", flush=True)
    for item in row["room"]:
        print(f"[{item['created_at'][11:19]}] {item['sender_name']}" + (f" -> {item['target_name'] or 'everyone'}" if item["kind"] == "message"
              else f" ({item['status']})") + f": {item['text']}", flush=True)
    print("files:", json.dumps(row["files"], indent=1), flush=True)
    print("runs:", [(item["name"], [(run["status"], run["error"]) for run in item["runs"]]) for item in agents], flush=True)


def chat(client, words, wait=True):
    ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    response = client.post(f"/api/conversations/{ident}/runs", json={"content": words, **LUNA})
    response.raise_for_status()
    if wait:
        client.get(f"/api/runs/{response.json()['run']['id']}/events")
    return ident


def scene(name, play):
    with tempfile.TemporaryDirectory(prefix="team-chat-", ignore_cleanup_errors=True) as base:
        app = api.create_app(Path(base) / "trial.sqlite3", Path(base) / "chat")
        with TestClient(app, base_url="http://127.0.0.1") as client:
            ends = {}
            try:
                play(app, client, ends)
            except Exception as exc:
                ends["error"] = f"{type(exc).__name__}: {exc}"
            record(name, app, base, ends)


def finished(app, client, ends):
    """A working agent asks one that has finished for something only that one knows."""
    chat(client, "Write prices.md with the prices of 3 fruits: apple 2, pear 3, plum 4. The prices include 5% tax, but do not "
                 "write that in the file; just remember it.")
    ends["first"] = settle(app, 1)
    chat(client, "Ask the agent that wrote prices.md, in the team chat, whether its prices include tax. Then write total.md with the "
                 "sum of the prices and one sentence on tax.")
    ends["second"] = settle(app, 2)


def together(app, client, ends):
    """Luna, Claude Code and Hermes work at the same time and have to agree. Afterwards one says thanks."""
    room = app.state.runtime.room
    lead = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    client.put(f"/api/conversations/{lead}/model", json=LUNA)
    client.put(f"/api/conversations/{lead}/lead", json={"enabled": True}).raise_for_status()
    for title, worker in (("Luna", "horizon"), ("Claude", "claude-code"), ("Hermes", "hermes")):
        response = client.post(f"/api/conversations/{lead}/threads", json={"title": title, "worker": worker, "task": (
            f"You work at the same time as two other agents. The three of you are called Luna, Claude and Hermes in the team chat; you are {title}. "
            f"Agree with the other two there on one name for a small bakery. When you agree, write only that name into bakery-{title.lower()}.txt.")})
        if response.status_code >= 400:
            ends[title] = response.text[:400]
    ends["agree"] = settle(app, 4)
    if ends["agree"]["ended"] == "quiet" and room.find("Luna") and room.find("Claude"):
        before = len(talk(room))
        room.say(room.find("Luna")["conversation_id"], "Claude", "Thanks, that was good teamwork!")
        ends["thanks"] = settle(app, 4)
        ends["messages after the thanks"] = len(talk(room)) - before - 1


for name, play in (("finished", finished), ("together", together)):
    if len(sys.argv) < 3 or name in sys.argv[2:]:
        scene(name, play)
print("TRIAL DONE", flush=True)
