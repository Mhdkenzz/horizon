"""Lead chats: they only coordinate, their threads do the work, and only reports come back."""
import json
import os
import stat
import time

import pytest
from fastapi.testclient import TestClient

from horizon import goals as goal_work
from horizon import leads as lead_work
from horizon import workers
from horizon.codex import CODEX_CONFIG
from horizon.errors import RunBusyError
from horizon.profiles import resolve_profile
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox
from horizon.workers import Job, claude_command, hermes_command

from test_ade import PATCH, ScriptedProvider, application, finish, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def _quick(monkeypatch, tmp_path):
    monkeypatch.setattr(lead_work, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(goal_work, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(goal_work, "BUSY_SECONDS", 0.02)
    # Never the programs of whoever runs the tests.
    monkeypatch.setenv("HORIZON_CLAUDE_BIN", str(tmp_path / "no-claude"))
    monkeypatch.setenv("HORIZON_HERMES_BIN", str(tmp_path / "no-hermes"))


def said(messages):
    return next(item["content"] for item in reversed(messages) if item["role"] == "user")


def guidance(messages):
    return "\n".join(str(item.get("content", "")) for item in messages if item["role"] == "developer")


class Team(ScriptedProvider):
    """Scripts the lead and the threads apart: ``lead(message, turn, messages)`` and ``work(message, turn, messages)``."""

    def __init__(self, lead, work=lambda message, turn, _: text(f"Report on: {message}")):
        super().__init__(None)
        self.lead, self.work = lead, work
        self.lead_seen, self.work_seen, self.tools = [], [], {}

    async def complete(self, messages, tools=None):
        message = said(messages)
        start = max(index for index, item in enumerate(messages) if item["role"] == "user")
        turn = sum(item["role"] == "tool" for item in messages[start:])
        leading = "This is a lead chat" in guidance(messages)
        (self.lead_seen if leading else self.work_seen).append(messages)
        self.tools["lead" if leading else message] = {item["function"]["name"]: item["function"] for item in tools or []}
        return (self.lead if leading else self.work)(message, turn, messages)


def starter(**thread):
    """A lead that starts one thread when the owner writes, and sums up its reports."""
    def lead(message, turn, messages):
        if message.startswith(lead_work.UPDATE_PREFIX):
            return text("News: " + message)
        return use("start_thread", **{"title": "Do the work", "task": "Do it", "worker": "horizon", **thread}) if turn == 0 \
            else text("I started a thread.")
    return lead


def serve(tmp_path, provider):
    return TestClient(application(tmp_path, provider), base_url="http://127.0.0.1")


def open_lead(client):
    ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    response = client.put(f"/api/conversations/{ident}/lead", json={"enabled": True})
    assert response.status_code == 200, response.text
    return ident


def tell(client, ident, content="Please get this done", **payload):
    response = client.post(f"/api/conversations/{ident}/runs", json={"content": content, **payload})
    assert response.status_code == 200, response.text
    return finish(client, response.json()["run"]["id"])


def threads(client, lead):
    return next(item for item in client.get("/api/leads").json()["leads"] if item["conversation_id"] == lead)["threads"]


def eventually(check, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError("It did not happen in time")


def ended(client, lead, status, number=1):
    return eventually(lambda: next((item for item in threads(client, lead)
                                    if item["number"] == number and item["status"] == status), None))


def words(client, ident, role="assistant"):
    return [item["content"] for item in client.get(f"/api/conversations/{ident}").json()["messages"] if item["role"] == role]


def add_program(monkeypatch, tmp_path, name, script):
    """A stand-in for a program. It logs its arguments, its input and its environment's names."""
    path = tmp_path / name
    path.write_text("#!/usr/bin/env python3\nimport json, os, sys, pathlib, time\n"
                    f"LOG = pathlib.Path({str(tmp_path / (name + '.log'))!r})\n"
                    "def log(**item):\n    with LOG.open('a') as out: out.write(json.dumps(item) + '\\n')\n" + script)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(f"HORIZON_{name.upper()}_BIN", str(path))
    log = tmp_path / (name + ".log")
    return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


CLAUDE = """
prompt = sys.stdin.read()
guide = pathlib.Path(sys.argv[sys.argv.index("--append-system-prompt-file") + 1])
log(argv=sys.argv[1:], prompt=prompt, cwd=os.getcwd(), env=sorted(os.environ), guidance=guide.read_text(), mode=guide.stat().st_mode & 0o777)
def say(**item): print(json.dumps(item), flush=True)
say(type="system", subtype="init", session_id="session-1")
say(type="assistant", message={"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "calc.py"}}]})
"""
CLAUDE_DONE = CLAUDE + 'say(type="result", is_error=False, result="Claude did: " + prompt)\n'


# The lead itself

def test_a_lead_only_coordinates_and_gets_the_report(tmp_path):
    provider = Team(starter())
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        assert thread["report"] == "Report on: Do it"
        eventually(lambda: any(item.startswith("News: ") for item in words(client, lead)))
        assert words(client, lead, "user") == ["Please get this done", "[Thread update] 1. Do the work is done"]
        assert words(client, thread["conversation_id"], "user") == ["Do it"]
    assert set(provider.tools["lead"]) == {"start_thread", "message_thread", "read_thread", "stop_thread"}
    assert "Report on: Do it" in guidance(provider.lead_seen[-1])
    # The thread's own conversation never reaches the lead, nor the lead's the thread.
    assert not any("Please get this done" in json.dumps(messages) for messages in provider.work_seen)


def test_a_small_local_model_can_lead(tmp_path):
    provider = Team(starter())
    provider.profile = resolve_profile("ollama", "qwen3:4b-instruct")
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
    assert set(provider.tools["lead"]) == {"start_thread", "message_thread", "read_thread", "stop_thread"}
    assert "write_file" in provider.tools["Do it"] and "start_thread" not in provider.tools["Do it"]  # Its threads stay small.


def test_a_normal_chat_has_no_thread_tools_and_the_switch_goes_both_ways(tmp_path):
    provider = Team(lambda *_: text("lead"), lambda *_: text("chat"))
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert client.put(f"/api/conversations/{lead}/lead", json={"enabled": False}).status_code == 200
        tell(client, lead, "And now?")
        assert words(client, lead) == ["lead", "chat"]
    assert "write_file" in provider.tools["And now?"] and "start_thread" not in provider.tools["And now?"]


def test_only_a_regular_chat_can_lead(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        room = client.post("/api/conversations", json={"mode": "agent_room"}).json()["conversation"]["id"]
        assert client.put(f"/api/conversations/{room}/lead", json={"enabled": True}).status_code == 422
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")["conversation_id"]
        assert client.put(f"/api/conversations/{thread}/lead", json={"enabled": True}).status_code == 422
        assert client.post("/api/goals", json={"text": "x", "conversation_id": lead}).status_code == 422
        assert client.post(f"/api/conversations/{room}/threads", json={"task": "x"}).status_code == 422


def test_a_thread_that_asks_waits_and_the_lead_can_answer_it(tmp_path):
    def lead(message, turn, _):
        if message.startswith(lead_work.UPDATE_PREFIX) and "needs an answer" in message:
            return use("message_thread", thread=1, message="Use blue") if turn == 0 else text("Answered.")
        return starter()(message, turn, _)

    def work(message, turn, _):
        return text("Done in blue.") if message == "Use blue" else text("Which colour do you want?")
    with serve(tmp_path, Team(lead, work)) as client:
        ident = open_lead(client)
        tell(client, ident)
        thread = ended(client, ident, "done")
        assert thread["report"] == "Done in blue."
        assert "Use blue" in words(client, thread["conversation_id"], "user")


@pytest.mark.parametrize("reply,question", [
    # Two real answers of a 4B model. It put the marker in the middle of a line, or left it out.
    ("Incomplete: The file 'returns.csv' was not found. Question for the user: Where is the 'returns.csv' file?",
     "Where is the 'returns.csv' file?"),
    ("The total is in sales.csv. Should the total from sales.csv be used as the value for 'total.txt'?",
     "Should the total from sales.csv be used as the value for 'total.txt'?"),
    ("**Incomplete: no access.** Question for the user: Which account?", "Which account?"),
    ("Blocked.\n\u00a0**Question for the user:** The account.", "The account."),
    ("**Quel dossier utiliser\u202f?\u202f**", "Quel dossier utiliser\u202f?"),
    ("It is ready. Should the webhook call `/export?format=csv`, or only the U.S. one?",
     "Should the webhook call `/export?format=csv`, or only the U.S. one?"),
    ("The card is not written yet.\n\n**Question for the user:** The name of your sister, for the card.",
     "The name of your sister, for the card."),
    ("I found no name, so there is no card yet. What is your sister's name?", "What is your sister's name?")])
def test_a_report_that_asks_waits_for_an_answer(tmp_path, reply, question):
    def work(message, turn, _):
        return text("Done.") if message == "Mona" else text(reply)
    with serve(tmp_path, Team(starter(), work)) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "needs_you")
        assert thread["question"] == question
        client.post(f"/api/threads/{thread['id']}/message", json={"text": "Mona"})
        ended(client, lead, "done")


# What the sea.txt thread of the saved outside-lead trial reported, after the opening that threads are now asked for.
UNWRITTEN = "Incomplete: `sea.txt` was not created or verified.\n\nNo permitted writable directory is available in this run."


def test_a_horizon_thread_that_says_it_is_incomplete_is_not_done(tmp_path):
    provider = Team(starter(), lambda *_: text(UNWRITTEN))
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "failed")["report"] == UNWRITTEN
        eventually(lambda: any("Do the work is not finished" in item for item in words(client, lead)))
    assert 'start the report with "Incomplete:"' in guidance(provider.work_seen[0])


@pytest.mark.parametrize("worker", ["claude", "hermes"])
def test_a_program_that_says_it_is_incomplete_is_not_done(tmp_path, monkeypatch, worker):
    script = CLAUDE + f'say(type="result", is_error=False, result={UNWRITTEN!r})\n' if worker == "claude" else f"print({UNWRITTEN!r})\n"
    add_program(monkeypatch, tmp_path, worker, script)
    with serve(tmp_path, Team(starter(worker={"claude": "claude-code"}.get(worker, worker)))) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "failed")["report"] == UNWRITTEN


@pytest.mark.parametrize("report,status", [
    ("Done. The old test file was incomplete, so I finished it.", "done"),
    ("Incomplete, skipped or failed checks: 0. All of it works.", "done"),
    ("Incomplete: none.", "done"), ("Incomplete: 0 of 3 parts work.", "failed"),
    ("> Incomplete: the build is down.\n\nThat was the old report. The build passes now.", "done"),
    ("## Incomplete ##\r\nThe file is not there.", "failed"),
    ("Incomplete tests are now whole: see test_calc.py.", "done"),
    ("Export complete. Question for the user: None.", "done"),
    ("Incomplete: nothing is written yet.\nQuestion for the user: Which folder?", "needs_you")])
def test_only_a_report_that_opens_as_incomplete_and_asks_nothing_is_unfinished(tmp_path, report, status):
    with serve(tmp_path, Team(starter(), lambda *_: text(report))) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, status)


# Two reports of qwen3:4b-instruct in saved runs of the handoff test. There was no total.txt in either.
MADE_UP = [
    "The total value from `sales.csv` is 412.\n\nI have written this value to `total.txt` in the format 'TOTAL 12' as requested.  \n\n"
    "Final output:  \nTOTAL 412  \n\nThe task is complete. No further action is needed.",
    "The file `sales.csv` contains a total value of 412. I have written this value to `total.txt` in the format 'TOTAL 12'.  \n\n"
    "Final report:  \nI read `sales.csv`, extracted the total value (412), and wrote it to `total.txt` as 'TOTAL 412'. The result is now "
    "in the file `total.txt`.  \n\nNote: The requested file `returns.csv` was not found, but since `sales.csv` was available and "
    "contained a total, I used it to fulfill the task."]


@pytest.mark.parametrize("report", MADE_UP)
def test_a_thread_that_claims_a_file_it_never_wrote_is_not_done(tmp_path, report):
    with serve(tmp_path, Team(starter(), lambda *_: text(report))) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "failed")["report"] == f"{lead_work.NOT_THERE}total.txt\n\n{report}"
        eventually(lambda: any("Do the work is not finished" in item for item in words(client, lead)))


def test_a_thread_that_wrote_the_file_it_claims_is_done(tmp_path):
    def work(message, turn, _):
        return use("write_file", path="out/total.txt", content="TOTAL 412\n") if turn == 0 else text("I wrote it to `total.txt`.")
    with serve(tmp_path, Team(starter(), work)) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "done")["report"] == "I wrote it to `total.txt`."


@pytest.mark.parametrize("worker", ["claude", "hermes"])
@pytest.mark.parametrize("written", [True, False])
def test_a_programs_claimed_file_is_looked_for_in_its_own_folder(tmp_path, monkeypatch, worker, written):
    report = "I created `poem.txt` with two lines."
    script = "pathlib.Path('poem.txt').write_text('The sea')\n" if written else ""
    script += CLAUDE + f'say(type="result", is_error=False, result={report!r})\n' if worker == "claude" else f"print({report!r})\n"
    add_program(monkeypatch, tmp_path, worker, script)
    with serve(tmp_path, Team(starter(worker={"claude": "claude-code"}.get(worker, worker)))) as client:
        if not written:  # One of the same name that belongs to others.
            (client.app.state.runtime.toolbox.workspace / "poem.txt").write_text("Not this one")
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "done" if written else "failed")["report"].endswith(report)


@pytest.mark.parametrize("report,claimed", [
    ("Saved as **`out/plan.md`**.", ["out/plan.md"]), ("The file `a.txt` has been created.", ["a.txt"]),
    ("I created `index.html`, `style.css` and `app.js`.", ["index.html", "style.css", "app.js"]),
    ("I wrote the total to total.txt.", ["total.txt"]), ("I wrote the total to other.txt.", []),  # Only the first is in the task.
    ("I created total.txt with one line.", ["total.txt"]), ("I created a Node.js server.", []), ("I created Node.js tests.", []),
    ("As the task asked, it was saved to `a.txt`.", []), ("I saved it to `a.txt` as the last step of the task.", ["a.txt"]),
    ("Added `report.pdf` to `.gitignore`.", []), ("Created `config.json` support in the loader.", []),
    ("The app saved its output to `a.json`.", []), ("When `a.json` was created, the test passed.", []),
    ("I wrote a script for converting Markdown into `report.pdf`.", []), ("I wrote it to `~/notes/a.md`.", []),
    ("I wrote `export.py`, and `report.pdf` is generated on demand.", ["export.py"]),
    ("Saved a temporary copy to `check.json` for validation.", []), ("Output saved to `a.txt`.", ["a.txt"]),
    ('Arc asked "Is this the goal?" and saved the answer to `GOAL.md`.', []), ("On a click the app saved it to `a.json`.", []),
    ("Read `b.csv`, added it up and wrote the sum to `a.txt`.", ["a.txt"]), ("**Result:** Saved to `a.txt`.", ["a.txt"]),
    ("I saved the report in `total.txt`.", ["total.txt"]), ("I wrote `total.txt`. No temporary files were needed.", ["total.txt"]),
    ("I wrote `export.py` to convert Markdown to `report.pdf`.", ["export.py"]), ("`report.pdf` is generated by CI.", []),
    ("I wrote a script that saves the rows to `out.csv`.", []), ("I wrote a script to turn notes into `out.pdf`.", []),
    ("`out.csv` was created by the nightly job.", []), ("I wrote `a.py` and saved its output to `a.log`.", ["a.py", "a.log"]),
    ("I wrote nothing to `total.txt`.", []), ("The total would be written to `total.txt`.", []), ("I couldn't create `a.txt`.", []),
    ("I read `sales.csv` and it has a total.", []), ("I created a summary of `sales.csv`.", []),
    ("I created `draft.txt`, then renamed it to `final.txt`.", []), ("I saved it to `a.txt` in `/home/me/notes`.", []),
    ("```\nSaved to `a.txt`\n```\nThat is what it prints.", []), ("See https://example.com/a.html, created today.", [])])
def test_only_a_plain_claim_counts_as_written(report, claimed):
    assert workers.claimed_files(report, "Write total.txt with Node.js") == claimed


def test_a_claimed_file_counts_as_there_when_that_cannot_be_ruled_out(tmp_path, monkeypatch):
    folder = tmp_path / "threads" / "poem"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "A.txt").write_text("")
    def missing(*names):
        return workers.missing_files(list(names), folder, tmp_path)
    assert missing("a.txt", str(folder / "sub/a.txt"), "threads/poem/sub/A.txt", "/elsewhere/b.txt", "../b.txt") == []
    assert missing("b.txt", "other/a.txt", str(folder / "b.txt")) == ["b.txt", "other/a.txt", str(folder / "b.txt")]
    assert workers.missing_files(["b.txt"], tmp_path / "gone", tmp_path) == []
    monkeypatch.setattr(workers, "MAX_SEARCHED", 1)
    assert missing("b.txt") == []
    monkeypatch.undo()
    (folder / "sub").chmod(0)
    try:
        assert missing("b.txt") == ([] if os.geteuid() else ["b.txt"])
    finally:
        (folder / "sub").chmod(0o700)


def test_looking_for_claims_stays_quick_in_a_long_report():
    started = time.monotonic()
    for piece in ("wrote to ", "`a.txt` ", "a.", "'", "wrote `", "created a.txt and "):
        workers.claimed_files(piece * (40_000 // len(piece)), "a.txt")
    workers.claimed_files("I wrote `a.txt`\n" + " " * 40_000 + "See `b.txt`.", "")
    assert time.monotonic() - started < 5


def test_the_owner_writes_to_a_thread_directly(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        tell(client, thread["conversation_id"], "Also this", provider="ollama", model="other")
        assert eventually(lambda: ended(client, lead, "done")["report"] == "Report on: Also this")


def test_a_lead_stops_going_on_by_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(lead_work, "MAX_LEAD_TURNS", 2)
    # A lead that answers every report with more work.
    def lead(message, turn, _):
        return use("start_thread", title="More", task="Do it", worker="horizon") if turn == 0 else text("Started.")
    with serve(tmp_path, Team(lead)) as client:
        ident = open_lead(client)
        tell(client, ident)
        eventually(lambda: any("I wait here until you write" in item for item in words(client, ident)))
        assert len(threads(client, ident)) == 3


def test_a_lead_sends_out_a_limited_amount_of_work(tmp_path, monkeypatch):
    monkeypatch.setattr(lead_work, "MAX_STARTS", 2)
    def lead(message, turn, _):
        if message.startswith(lead_work.UPDATE_PREFIX):
            return text("ok")
        return use("start_thread", title=f"Part {turn}", task="Do it", worker="horizon") if turn < 4 else text("Started.")
    with serve(tmp_path, Team(lead)) as client:
        ident = open_lead(client)
        tell(client, ident)
        assert len(threads(client, ident)) == 2


def test_threads_wait_for_a_free_place(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_THREADS", "1")
    going = {"on": False}

    class Slow(Team):
        async def complete(self, messages, tools=None):
            import asyncio
            while said(messages).startswith("Slow") and not going["on"]:
                await asyncio.sleep(0.02)
            return await super().complete(messages, tools)
    with serve(tmp_path, Slow(lambda *_: text("ok"))) as client:
        lead = open_lead(client)
        for task in ("Slow one", "Slow two"):
            assert client.post(f"/api/conversations/{lead}/threads", json={"task": task}).status_code == 200
        ended(client, lead, "working")
        assert eventually(lambda: threads(client, lead)[1]["note"] or threads(client, lead)[0]["note"]).startswith("Waiting for a free place")
        assert sorted(item["status"] for item in threads(client, lead)) == ["queued", "working"]
        going["on"] = True
        ended(client, lead, "done", 1), ended(client, lead, "done", 2)


def test_stopping_a_thread_cancels_its_run(tmp_path):
    class Stuck(Team):
        async def complete(self, messages, tools=None):
            import asyncio
            if said(messages) == "Forever":
                await asyncio.sleep(60)
            return await super().complete(messages, tools)
    with serve(tmp_path, Stuck(lambda *_: text("ok"))) as client:
        lead = open_lead(client)
        client.post(f"/api/conversations/{lead}/threads", json={"task": "Forever"})
        thread = ended(client, lead, "working")
        assert client.post(f"/api/threads/{thread['id']}/stop").json()["thread"]["status"] == "stopped"
        eventually(lambda: client.get(f"/api/conversations/{thread['conversation_id']}/runs").json()["runs"][0]["status"] == "cancelled")
        time.sleep(0.2)
        assert threads(client, lead)[0]["status"] == "stopped"
        assert client.post(f"/api/threads/{thread['id']}/stop").status_code == 409


@pytest.mark.parametrize("resumes", ["0", "1"])
def test_threads_go_on_after_a_restart(tmp_path, monkeypatch, resumes):
    """Once, whoever does it: the runtime's own resume when it is on, else the lead's supervisor."""
    monkeypatch.setenv("HORIZON_AUTO_RESUME", resumes)
    monkeypatch.setattr("horizon.ledger.LEASE_SECONDS", 1.5)
    class Stuck(Team):
        async def complete(self, messages, tools=None):
            import asyncio
            if said(messages) == "Long work":
                await asyncio.sleep(60)
            return await super().complete(messages, tools)
    with serve(tmp_path, Stuck(lambda *_: text("ok"))) as client:
        lead = open_lead(client)
        client.post(f"/api/conversations/{lead}/threads", json={"task": "Long work"})
        ended(client, lead, "working")
    with serve(tmp_path, Team(lambda *_: text("ok"))) as client:
        thread = ended(client, lead, "done")
        time.sleep(0.5)
        assert words(client, thread["conversation_id"], "user") == ["Long work"] + ([] if resumes == "1" else [lead_work.CONTINUE])
        assert len(client.get(f"/api/conversations/{thread['conversation_id']}/runs").json()["runs"]) == 2


@pytest.mark.parametrize("crash", [False, True])
def test_an_outside_program_is_sent_on_once_after_a_restart(tmp_path, monkeypatch, crash):
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    monkeypatch.setattr("horizon.ledger.LEASE_SECONDS", 1.5)
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE + """
if len(LOG.read_text().splitlines()) == 1: time.sleep(60)
say(type="result", is_error=False, result="Done.")
""")
    with serve(tmp_path, Team(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "working")
        eventually(lambda: (tmp_path / "claude.log").exists())
        run = client.get(f"/api/conversations/{thread['conversation_id']}/runs").json()["runs"][0]["id"]
        eventually(lambda: client.app.state.runtime.leads.thread(thread["id"])["session"])
    if crash:  # As a killed server leaves it: still running, with no one to let it go.
        store = client.app.state.runtime.store
        store._transaction(lambda conn: (
            conn.execute("UPDATE runs SET status='running' WHERE id=?", (run,)),
            conn.execute("UPDATE lead_threads SET status='working',message=NULL,restarts=0 WHERE id=?", (thread["id"],))))
    with serve(tmp_path, Team(lambda *_: text("ok"))) as client:
        assert ended(client, lead, "done")["report"] == "Done."
        time.sleep(0.5)
    first, second = calls()
    assert second["argv"][second["argv"].index("--resume") + 1] == "session-1"


def test_a_thread_can_take_its_task_up_as_a_goal(tmp_path):
    def work(message, turn, messages):
        if message.startswith(goal_work.CHECK_PREFIX):
            return text("It is all there.\nGOAL MET")
        if message.startswith(goal_work.STEP_PREFIX):
            return text("Step done.")
        return use("start_goal", goal="Do it") if turn == 0 else text("I will work on it.")

    class Planner(Team):
        async def complete(self, messages, tools=None):
            system = messages[0]["content"]
            if system.startswith("You plan work"):
                return text('{"steps": ["One"]}')
            if system.startswith("You steer"):
                return text('{"step_done": true, "next": []}')
            return await super().complete(messages, tools)
    with serve(tmp_path, Planner(starter(), work)) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert "It is all there." in ended(client, lead, "done")["report"]


def test_the_memory_does_not_learn_from_the_leads_words(tmp_path, monkeypatch):
    with serve(tmp_path, Team(starter())) as client:
        runtime, scheduled = client.app.state.runtime, []
        monkeypatch.setattr(runtime, "_schedule_after_run", lambda run_id, conversation, provider, content, *rest: scheduled.append(content))
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        eventually(lambda: len(words(client, lead, "user")) == 2 and len(words(client, lead)) >= 2)
        tell(client, thread["conversation_id"], "My own words")
        eventually(lambda: "My own words" in scheduled)
    assert set(scheduled) == {"Please get this done", "My own words"}


# Subagents of a Horizon thread

def test_a_thread_with_subagents_asks_read_only_helpers(tmp_path):
    def work(message, turn, messages):
        if message.startswith("Where"):
            return use("read_file", path="notes.txt") if turn == 0 else text("In notes.txt: " + message)
        return use("ask_helpers", questions=["Where is a?", "Where is b?"]) if turn == 0 else text(messages[-1]["content"])
    provider = Team(starter(subagents=True), work)
    with serve(tmp_path, provider) as client:
        (tmp_path / "chat" / "notes.txt").write_text("a and b\n")
        lead = open_lead(client)
        tell(client, lead)
        report = ended(client, lead, "done")["report"]
    assert "In notes.txt: Where is a?" in report and "In notes.txt: Where is b?" in report
    assert set(provider.tools["Where is a?"]) <= {"list_files", "read_file", "read_artifact"}
    assert "ask_helpers" in provider.tools["Do it"]


def test_a_thread_without_subagents_has_no_helpers(tmp_path):
    provider = Team(starter())
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
    assert "ask_helpers" not in provider.tools["Do it"]


# Claude Code and Hermes

def test_only_installed_workers_are_offered(tmp_path):
    provider = Team(starter())
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert client.post(f"/api/conversations/{lead}/threads", json={"task": "x", "worker": "hermes"}).status_code == 422
    assert provider.tools["lead"]["start_thread"]["parameters"]["properties"]["worker"]["enum"] == ["horizon"]


def test_claude_code_works_in_a_thread_and_remembers_its_session(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("HORIZON_GMAIL_CLIENT_SECRET", "secret")
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter(worker="claude-code", subagents=True))) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        assert thread["report"] == "Claude did: Do it" and thread["worker_label"] == "Claude Code"
        tell(client, thread["conversation_id"], "Go on")
        ended(client, lead, "done")
    first, second = calls()
    assert first["prompt"] == "Do it" and "/chat/threads/do-the-work-" in first["cwd"]
    assert not {"ANTHROPIC_API_KEY", "HORIZON_GMAIL_CLIENT_SECRET"} & set(first["env"])
    assert "--resume" not in first["argv"] and second["argv"][second["argv"].index("--resume") + 1] == "session-1"
    assert "Agent" in first["argv"][first["argv"].index("--tools") + 1]


def test_claude_code_changes_a_repository_copy_and_horizon_tests_it(tmp_path, monkeypatch, repo, bubblewrap):  # noqa: F811
    from conftest import git
    (repo / "test_calc.py").write_text("import unittest, calc\nclass T(unittest.TestCase):\n    def test(self):\n"
                                       "        self.assertEqual(calc.add(2, 3), 5)\n")
    git(repo, "add", "."), git(repo, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "test")
    # The first run commits, which it is told not to do. The second breaks the code.
    add_program(monkeypatch, tmp_path, "claude", CLAUDE + """
import subprocess
good = "break" not in prompt
pathlib.Path("calc.py").write_text("def add(a, b):\\n    return a %s b\\n" % ("+" if good else "*"))
if good: subprocess.run(["git", "-c", "user.name=C", "-c", "user.email=c@c", "commit", "-qam", "fix"], check=True)
say(type="result", is_error=False, result="Fixed.")
""")
    with serve(tmp_path, Team(starter(worker="claude-code", repository="repo"))) as client:
        assert client.post("/api/repositories", json={"path": str(repo)}).status_code == 200
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "review")
        assert "it passes" in thread["report"]
        assert (repo / "calc.py").read_text().endswith("a - b\n")
        client.post(f"/api/threads/{thread['id']}/message", json={"text": "break it"})
        assert "does not pass" in ended(client, lead, "failed")["report"]
        client.post(f"/api/threads/{thread['id']}/message", json={"text": "repair"})
        ended(client, lead, "review")
        run = client.get(f"/api/conversations/{thread['conversation_id']}/runs").json()["runs"][0]
        review = client.get(f"/api/coding/tasks/{run['task_id']}/review").json()
        assert "+    return a + b" in review["diff"]
        accepted = client.post(f"/api/coding/tasks/{run['task_id']}/decision", json={"decision": "accepted", "digest": review["digest"]})
        assert accepted.status_code == 200, accepted.text
        assert threads(client, lead)[0]["status"] == "accepted"
        assert client.post(f"/api/threads/{thread['id']}/message", json={"text": "more"}).status_code == 409


@pytest.mark.parametrize("written,status", [(True, "review"), (False, "failed")])
def test_a_claimed_file_is_looked_for_in_the_copy_of_the_repository(tmp_path, monkeypatch, repo, written, status):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE + ("pathlib.Path('notes.md').write_text('x')\n" if written else "")
                + "say(type='result', is_error=False, result='I created `notes.md`.')\n")
    if not written:
        (repo / "notes.md").write_text("Only in the repository itself")
    with serve(tmp_path, Team(starter(worker="claude-code", repository="repo"))) as client:
        assert client.post("/api/repositories", json={"path": str(repo)}).status_code == 200
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, status)


def test_a_claimed_file_is_looked_for_where_the_run_worked(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
        runtime, report = client.app.state.runtime, "I wrote `report.pdf`."
        thread = runtime.leads.threads(lead)[0]
        run, supervisor = runtime.store.latest_run(thread["conversation_id"]), lead_work.Supervisor(runtime.leads)
        inputs, copy = runtime.ledger.inputs(run["id"]), tmp_path / "copy"
        copy.mkdir()
        assert supervisor._missing(thread, run, report) == ["report.pdf"]
        # A goal in a thread without a repository can work in a copy of one.
        runtime.ledger.inputs = lambda _: {**inputs, "task_id": "of-the-goal"}
        runtime.workspaces.task = {"of-the-goal": {"path": str(copy)}}.get
        assert supervisor._missing(thread, run, report) == ["report.pdf"]
        (copy / "report.pdf").write_text("")
        assert supervisor._missing(thread, run, report) == []
        # What is not known any more must not keep the thread from ending.
        runtime.workspaces.task = lambda _: None
        assert supervisor._missing(thread, run, report) == []
        runtime.ledger.inputs = lambda _: None
        assert supervisor._missing(thread, run, report) == []


def test_a_horizon_thread_works_on_a_repository(tmp_path, repo, bubblewrap):  # noqa: F811
    (repo / "test_calc.py").write_text("import unittest, calc\nclass T(unittest.TestCase):\n    def test(self):\n"
                                       "        self.assertEqual(calc.add(2, 3), 5)\n")
    from conftest import git
    git(repo, "add", "."), git(repo, "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "test")

    def work(message, turn, messages):
        return use("apply_patch", patch=PATCH) if not any("apply_patch" in json.dumps(item) for item in messages
                                                          if item["role"] in ("assistant", "tool")) else text("Fixed add.")
    with serve(tmp_path, Team(starter(repository="repo"), work)) as client:
        client.post("/api/repositories", json={"path": str(repo)})
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "review")


def test_a_usage_limit_makes_the_thread_wait(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE + """
if len(LOG.read_text().splitlines()) == 1:
    say(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": time.time() + 3600, "utilization": 1})
    say(type="result", is_error=True, result="You've hit your limit")
else: say(type="result", is_error=False, result="Done.")
""")
    with serve(tmp_path, Team(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        note = eventually(lambda: threads(client, lead)[0]["note"])
        assert note.startswith("Waiting for Claude Code's usage limit to reset at") and len(calls()) == 1
        client.app.state.runtime.leads.hold_worker("claude-code", 0)
        assert ended(client, lead, "done")["report"] == "Done."
    assert "Look at what is already there" in calls()[1]["prompt"]


def test_the_runs_per_day_are_limited(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_WORKER_RUNS_PER_DAY", "1")
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
        client.post(f"/api/conversations/{lead}/threads", json={"task": "Two", "worker": "claude-code"})
        assert "has had its 1 runs" in eventually(lambda: ended(client, lead, "queued", 2)["note"])
        assert client.get("/api/leads").json()["workers"][1]["runs_today"] == 1
    assert len(calls()) == 1


def test_a_program_that_hangs_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(lead_work, "limits", lambda: {"running": 3, "running_external": 2, "runs_per_day": 9, "minutes": 1 / 60})
    add_program(monkeypatch, tmp_path, "claude", CLAUDE + "log(pid=os.getpid())\ntime.sleep(60)\n")
    with serve(tmp_path, Team(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert "was stopped after" in ended(client, lead, "failed")["report"]
    pid = json.loads((tmp_path / "claude.log").read_text().splitlines()[1])["pid"]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_failed_program_says_why(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE + 'say(type="result", is_error=True, result="Not signed in")\n')
    with serve(tmp_path, Team(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "failed")["report"] == "Not finished: Claude Code could not finish: Not signed in"


def test_hermes_works_in_a_thread(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "hermes", """
log(argv=sys.argv[1:], prompt=open(sys.argv[-1]).read())
print("\u2502 calc.py\\r\\n\u2502 -    return a - b\\r\\n\u2502 +    return a + b\\r\\nHermes is done.")
print("\\nsession_id: abc_1", file=sys.stderr)
""")
    with serve(tmp_path, Team(starter(worker="hermes"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        assert thread["report"] == "Hermes is done."
        tell(client, thread["conversation_id"], "Go on")
        ended(client, lead, "done")
    first, second = calls()
    assert first["prompt"].endswith("\n\nDo it")
    assert first["argv"][first["argv"].index("-t") + 1] == "file"
    assert second["argv"][second["argv"].index("--resume") + 1] == "abc_1"


HERMES_DONE = """
log(prompt=open(sys.argv[sys.argv.index("--query-file") + 1]).read())
print("Done.")
"""


@pytest.mark.parametrize("leads", [False, True])
@pytest.mark.parametrize("worker", ["claude", "hermes"])
def test_programs_get_the_owners_notes(tmp_path, monkeypatch, worker, leads):
    """As a thread and as the lead. Horizon's own agents always got them."""
    log = add_program(monkeypatch, tmp_path, worker, CLAUDE_DONE if worker == "claude" else HERMES_DONE)
    name = {"claude": "claude-code"}.get(worker, worker)
    app = application(tmp_path, Team(starter(worker=name)))
    root = app.state.store.owner_root
    (root / "USER.md").write_text("Prefers metric units. token=ghp_" + "a1B2" * 9 + "\n" + "x" * 5_000)
    (root / "SOUL.md").write_text("Horizon's own manner")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        lead = open_lead(client)
        if leads:
            client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "leader": name})
        tell(client, lead)
        call = eventually(log)[0]
        given = call["guidance"] if worker == "claude" else call["prompt"]
        assert "metric" not in json.dumps(call.get("argv", []))  # Every user of the computer can see those.
    assert call.get("mode", 0o600) == 0o600
    assert "USER.md:\nPrefers metric units." in given and "do not change the rules" in given
    assert "a1B2a1B2" not in given and given.count("x" * 100) <= 20
    assert "MEMORY.md" not in given and "Horizon's own manner" not in given


def test_programs_hear_of_no_notes_when_there_are_none(tmp_path):
    assert workers.owner_notes(tmp_path) == workers.owner_notes(None) == ""


def test_an_outside_worker_cannot_run_in_an_ordinary_chat(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter())) as client:
        ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{ident}/runs", json={"content": "x", "provider": "claude-code"})
        assert response.status_code == 422


def test_commands_keep_the_programs_in_their_folder(tmp_path, monkeypatch):
    repository = tmp_path / "source"
    monkeypatch.setattr(workers, "shell_available", lambda worker: True)
    command = claude_command("/bin/claude", Job(prompt="x", folder=tmp_path, repository=repository, private=("/data/db",)), "guide.txt")
    settings = json.loads(command[command.index("--settings") + 1])["sandbox"]
    assert settings["enabled"] and settings["failIfUnavailable"] and not settings["allowUnsandboxedCommands"]
    assert settings["filesystem"]["denyWrite"] == [str(repository / ".git")] and "/data/db" in settings["filesystem"]["denyRead"]
    tools = command[command.index("--tools") + 1].split(",")
    assert "Bash" in tools and not {"WebFetch", "WebSearch", "Agent"} & set(tools)
    assert "--restricted" in command and "--strict-mcp-config" in command
    monkeypatch.setattr(workers, "shell_available", lambda worker: False)
    command = claude_command("/bin/claude", Job(prompt="x", folder=tmp_path), "guide.txt")
    assert "--settings" not in command and "Bash" not in command[command.index("--tools") + 1]
    command = hermes_command("/bin/hermes", Job(prompt="x", folder=tmp_path, subagents=True), "p")
    assert command[command.index("-t") + 1] == "file,delegation"


def test_codex_starts_no_subagents_of_its_own():
    """A model's catalog entry can turn them on whatever the feature flags say; only this setting is final."""
    assert "agents.enabled=false" in CODEX_CONFIG


def test_a_lead_reads_a_long_report_whole(tmp_path):
    def lead(message, turn, messages):
        if message == "Read it":
            return use("read_thread", thread=1) if turn == 0 else text(str("THE END" in messages[-1]["content"]))
        return starter()(message, turn, messages)
    with serve(tmp_path, Team(lead, lambda *_: text("word " * 1500 + "THE END"))) as client:
        ident = open_lead(client)
        tell(client, ident)
        ended(client, ident, "done")
        eventually(lambda: len(words(client, ident, "user")) == 2 and len(words(client, ident)) == 2)
        tell(client, ident, "Read it")
        assert words(client, ident)[-1] == "True"


def test_helpers_answers_come_back_whole(tmp_path):
    def work(message, turn, messages):
        if message.startswith("Where"):
            return text("word " * 300 + message)
        return use("ask_helpers", questions=["Where is a?", "Where is b?"]) if turn == 0 else text(
            str(all(f"word Where is {name}?" in messages[-1]["content"] for name in "ab")))
    with serve(tmp_path, Team(starter(subagents=True), work)) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "done")["report"] == "True"


# Threads and leads that stop, fail or wait

def test_a_stopped_thread_is_not_resumed_later(tmp_path, monkeypatch):
    """An outage plans a resume. Stopping the thread before then has to call it off."""
    from horizon import runtime_recovery
    from horizon.providers import ProviderUnavailable
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    monkeypatch.setattr(runtime_recovery, "CHAT_RETRY_WAITS", ())

    def work(message, turn, _):
        if turn == 0:
            return use("list_files")
        raise ProviderUnavailable("Could not connect to provider")
    with serve(tmp_path, Team(starter(), work)) as client:
        lead = open_lead(client)
        tell(client, lead)
        ledger = client.app.state.runtime.ledger
        thread = ended(client, lead, "working")
        latest = lambda: client.get(f"/api/conversations/{thread['conversation_id']}/runs").json()["runs"][0]
        eventually(lambda: latest()["status"] == "failed")
        assert ledger.resume_planned(latest()["id"])
        assert client.post(f"/api/threads/{thread['id']}/stop").status_code == 200
        assert not ledger.resume_planned(latest()["id"])


def test_a_lead_turn_that_an_outage_stops_is_resumed(tmp_path, monkeypatch):
    """Nobody else would ask again: the owner did not send this message."""
    from horizon import runtime_recovery
    from horizon.providers import ProviderUnavailable
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    monkeypatch.setattr(runtime_recovery, "CHAT_RETRY_WAITS", ())

    def lead(message, turn, messages):
        if message.startswith(lead_work.UPDATE_PREFIX):
            raise ProviderUnavailable("Could not connect to provider")
        return starter()(message, turn, messages)
    with serve(tmp_path, Team(lead)) as client:
        ident = open_lead(client)
        tell(client, ident)
        run = eventually(lambda: next((item for item in client.get(f"/api/conversations/{ident}/runs").json()["runs"]
                                       if item["status"] == "failed"), None))
        assert client.app.state.runtime.ledger.resume_planned(run["id"])


def test_news_survives_a_message_that_could_not_start(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        ident = open_lead(client)
        tell(client, ident)
        ended(client, ident, "done")
        eventually(lambda: len(words(client, ident)) == 2)
        leads = client.app.state.runtime.leads
        # The lead is busy, so the supervisor cannot tell it either.
        run = leads.runtime.ledger.start(ident, "ollama", "test-model", "chat", "Busy", {}, owner="other")
        untold = lambda: leads._rows("SELECT id FROM lead_threads WHERE told=0")
        leads._write("UPDATE lead_threads SET told=0")
        assert client.post(f"/api/conversations/{ident}/runs", json={"content": "Hello?"}).status_code == 409
        assert len(untold()) == 1
        leads.runtime.ledger.finish(run["id"], "completed")
        eventually(lambda: not untold())


def test_the_memory_does_not_read_the_leads_words_as_the_owners(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")["conversation_id"]
        eventually(lambda: len(words(client, lead)) == 2)
        store = client.app.state.runtime.store
        for ident, expected in ((lead, ["Please get this done"]), (thread, [])):
            tell(client, ident, "My own words")
            history = store.recent_auto_memory_messages(ident, store.latest_run(ident)["id"], user_limit=5, assistant_limit=0)
            assert [item["content"] for item in history] == expected


def test_hermes_gets_its_task_again_after_a_restart(tmp_path, monkeypatch):
    """Hermes names its session only when it ends, so a run that was cut off cannot be continued by session."""
    calls = add_program(monkeypatch, tmp_path, "hermes", """
log(argv=sys.argv[1:], prompt=open(sys.argv[-1]).read())
if len(LOG.read_text().splitlines()) < 3: time.sleep(60)
print("Hermes is done.", end="")
""")
    with serve(tmp_path, Team(starter(worker="hermes"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        eventually(lambda: (tmp_path / "hermes.log").exists())
    with serve(tmp_path, Team(lambda *_: text("ok"))) as client:
        eventually(lambda: len(calls()) == 2)
    with serve(tmp_path, Team(lambda *_: text("ok"))) as client:
        ended(client, lead, "done")
    for call in calls()[1:]:
        assert "Horizon restarted" in call["prompt"] and call["prompt"].count("Do it") == 1


def test_another_threads_usage_limit_does_not_restart_failed_work(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE + """
while not (LOG.parent / "go").exists(): time.sleep(0.02)
say(type="result", is_error=True, result="Not signed in")
""")
    with serve(tmp_path, Team(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "working")
        client.app.state.runtime.leads.hold_worker("claude-code", time.time() + 3600)
        (tmp_path / "go").touch()
        assert "Not signed in" in ended(client, lead, "failed")["report"]
    assert len(calls()) == 1


def test_a_program_that_leaves_something_running_still_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "STOP_SECONDS", 0.5)
    add_program(monkeypatch, tmp_path, "claude", CLAUDE + """
import subprocess
subprocess.Popen(["sleep", "15"], start_new_session=True)  # It keeps the output open.
print(json.dumps({"type": "result", "is_error": False, "result": "Done."}), end="", flush=True)  # Nothing ends this line.
""")
    with serve(tmp_path, Team(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        began = time.monotonic()
        assert ended(client, lead, "done")["report"] == "Done."
        assert time.monotonic() - began < 10


# Two things at once

def offline(tmp_path, worker="horizon", task="Do it"):
    """A lead with one thread, and nothing that runs by itself."""
    store = Store(tmp_path / "leads.sqlite")
    runtime = Runtime(store, Toolbox(tmp_path / "files"), ScriptedProvider(lambda *_: text("ok")))
    leads = runtime.leads = lead_work.Leads(store, runtime)
    lead = store.create_conversation()["id"]
    leads.switch(lead, True)
    leads._available = lambda: [lead_work.HORIZON, lead_work.CLAUDE, lead_work.HERMES]
    return leads, lead_work.Supervisor(leads), lead, leads.create(lead, task, worker=worker, provider="ollama", model="test-model")


def ran(leads, thread, status, error=None, **config):
    """A run of a thread that has ended."""
    run = leads.runtime.ledger.start(thread["conversation_id"], "ollama", "test-model", "chat", thread["message"] or "Do it", config)["id"]
    leads._update(thread["id"], status="working", message=None, message_id=None)
    leads.runtime.ledger.finish(run, status, error=error)
    return run


def test_a_thread_stopped_just_before_its_start_does_not_run(tmp_path):
    leads, _, _, thread = offline(tmp_path)
    leads.stop(thread)
    with pytest.raises(RunBusyError):
        leads.launch(thread, thread["message"], request_id=thread["message_id"])
    assert leads.thread(thread["id"])["status"] == "stopped" and not leads.store.runs(thread["conversation_id"])


def test_a_run_that_goes_on_meanwhile_is_not_settled(tmp_path):
    leads, supervisor, _, thread = offline(tmp_path)
    old = ran(leads, thread, "failed")
    latest = leads.store.get_run(old)
    leads.runtime.ledger.start(thread["conversation_id"], "ollama", "test-model", "chat", "Do it", {}, parent_id=old)
    leads.store.latest_run = lambda *_, **__: latest  # Read just before it was resumed.
    supervisor._settle(leads.thread(thread["id"]))
    assert leads.thread(thread["id"])["status"] == "working"


@pytest.mark.parametrize("goal_after_run, expected", [(False, "done"), (True, "stopped")])
def test_stopped_goal_order_with_same_timestamp_settles_correctly(tmp_path, goal_after_run, expected):
    leads, supervisor, _, thread = offline(tmp_path)
    goals = leads.runtime.goals = goal_work.Goals(leads.store)
    if goal_after_run:
        run_id = ran(leads, thread, "completed")
        goal = goals.create("Unrelated goal", "ollama", "test-model", conversation_id=thread["conversation_id"])
    else:
        goal = goals.create("Unrelated goal", "ollama", "test-model", conversation_id=thread["conversation_id"])
        run_id = ran(leads, thread, "completed")
    run = leads.store.get_run(run_id)
    leads.store._transaction(lambda conn: conn.execute(
        "UPDATE goals SET created_at=? WHERE id=?", (run["created_at"], goal["id"])))
    goals.update(goal["id"], status="stopped", decided=True)

    supervisor._settle(leads.thread(thread["id"]))

    assert leads.thread(thread["id"])["status"] == expected


def test_stopped_goal_linked_to_run_still_stops_an_older_goal(tmp_path):
    leads, supervisor, _, thread = offline(tmp_path)
    goals = leads.runtime.goals = goal_work.Goals(leads.store)
    goal = goals.create("Linked goal", "ollama", "test-model", conversation_id=thread["conversation_id"])
    goals.update(goal["id"], status="stopped", decided=True)
    run_id = ran(leads, thread, "completed", goal_id=goal["id"])
    run = leads.store.get_run(run_id)
    leads.store._transaction(lambda conn: conn.execute(
        "UPDATE goals SET created_at=? WHERE id=?", (run["created_at"], goal["id"])))

    supervisor._settle(leads.thread(thread["id"]))

    assert leads.thread(thread["id"])["status"] == "stopped"


def test_work_resumed_by_hand_is_not_sent_again(tmp_path):
    leads, supervisor, _, thread = offline(tmp_path, "hermes")
    run = ran(leads, thread, "interrupted")
    supervisor._settle(leads.thread(thread["id"]))
    assert leads.thread(thread["id"])["status"] == "queued"
    leads.runtime.ledger.start(thread["conversation_id"], "ollama", "test-model", "chat", "Do it", {}, parent_id=run,
                               within=leads.taken_up(run))
    now = leads.thread(thread["id"])
    assert (now["status"], now["message"], now["message_id"]) == ("working", None, None)


def test_a_task_that_quotes_the_retry_words_stays_whole(tmp_path):
    task = "Explain this:" + lead_work.TASK_AGAIN + "Nothing"
    leads, supervisor, _, thread = offline(tmp_path, "hermes", task)
    ran(leads, thread, "interrupted")
    supervisor._settle(leads.thread(thread["id"]))
    again = leads.thread(thread["id"])
    assert again["message"].endswith(lead_work.TASK_AGAIN + task)
    ran(leads, again, "interrupted", thread_task=leads.task_of(again["retries"]))
    supervisor._settle(leads.thread(thread["id"]))
    assert leads.thread(thread["id"])["message"] == again["message"]


def test_only_news_that_a_turn_shows_counts_as_told(tmp_path):
    leads, supervisor, lead, thread = offline(tmp_path)
    for _ in range(lead_work.SHOWN_THREADS):
        leads.create(lead, "Wait", worker="horizon", provider="ollama", model="test-model")
    supervisor._end(thread, "done", "First report", only=("queued",))
    turn = leads.lead_turn(lead, owner=True)
    assert "First report" in turn.config["thread_context"]
    time.sleep(0.005)
    leads._update(thread["id"], report="Second report", told=0)  # It reports again before the turn begins.
    leads.store._transaction(lambda conn: turn.begin(conn, "run"))
    assert leads.thread(thread["id"])["told"] == 0
    turn = leads.lead_turn(lead, owner=True)
    leads.store._transaction(lambda conn: turn.begin(conn, "run"))
    assert leads.thread(thread["id"])["told"] == 1


def test_news_waits_for_a_lead_turn_that_will_be_resumed(tmp_path):
    leads, supervisor, lead, thread = offline(tmp_path)
    ledger = leads.runtime.ledger
    leads.runtime.auto_resume = leads.runtime.resume
    ledger.finish(ledger.start(lead, "ollama", "test-model", "chat", "[Thread update] x", {})["id"], "interrupted")
    supervisor._end(thread, "done", "Report", only=("queued",))
    supervisor._tell(leads.lead(lead))
    assert len(leads.store.runs(lead)) == 1 and leads.thread(thread["id"])["told"] == 0


def test_an_older_database_gets_the_new_column(tmp_path):
    leads, _, _, thread = offline(tmp_path)
    leads._write("ALTER TABLE lead_threads DROP COLUMN retries")
    assert lead_work.Leads(leads.store, leads.runtime).thread(thread["id"])["retries"] is None


# Claude Code or Hermes as the lead

# Talks to Horizon the way Claude Code does, over the MCP server it is given.
CLAUDE_LEAD = CLAUDE + """
import subprocess
def option(name): return sys.argv[sys.argv.index(name) + 1]
spec = json.loads(option("--mcp-config"))["mcpServers"]["horizon"]
server = subprocess.Popen([spec["command"], *spec["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
def rpc(method, **params):
    server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\\n"); server.stdin.flush()
    return json.loads(server.stdout.readline())
def tool(name, **arguments):
    say(type="assistant", message={"content": [{"type": "tool_use", "name": "mcp__horizon__" + name, "input": arguments}]})
    return json.loads(rpc("tools/call", name=name, arguments=arguments)["result"]["content"][0]["text"])
rpc("initialize", protocolVersion="2025-06-18")
tools = [item["name"] for item in rpc("tools/list")["result"]["tools"]]
message = prompt.split("The message to answer:\\n")[-1]
def reply(text): say(type="result", is_error=False, result=text)
"""
# Hermes gets its prompt as a file and asks for tools at the end of its reply.
HERMES_LEAD = """
prompt = pathlib.Path(sys.argv[sys.argv.index("--query-file") + 1]).read_text()
log(argv=sys.argv[1:], prompt=prompt)
print("session_id: hermes-1", file=sys.stderr)
message = prompt.split("The message to answer:\\n")[-1]
def ask(*calls): print("```horizon"); [print(json.dumps({"tool": name, "arguments": given})) for name, given in calls]; print("```")
"""


def lead_with(client, leader):
    ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    response = client.put(f"/api/conversations/{ident}/lead", json={"enabled": True, "leader": leader})
    assert response.status_code == 200, response.text
    return ident


def board_of(client, ident):
    return next(item for item in client.get("/api/leads").json()["leads"] if item["conversation_id"] == ident)


def test_claude_code_leads_all_three_kinds_of_threads(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE + """
if "This is a lead chat" not in guide.read_text():
    say(type="result", is_error=False, result="Claude did: " + prompt); sys.exit()
""" + CLAUDE_LEAD[len(CLAUDE):] + """
if message.startswith("[Thread update]"): reply("News: " + message); sys.exit()
log(tools=tools, started=[tool("start_thread", title="Part " + name, task="Do " + name, worker=name, subagents=True)
                          for name in ("horizon", "claude-code", "hermes")],
    wrong=[tool("start_thread", title="x"), tool("read_thread", thread=9), tool("write_file", path="x")])
reply("I started three threads.")
""")
    add_program(monkeypatch, tmp_path, "hermes", HERMES_LEAD + 'print("Hermes did it")\n')
    with serve(tmp_path, Team(starter())) as client:
        lead = lead_with(client, "claude-code")
        run = tell(client, lead)["run"]
        assert run["status"] == "completed", run
        reports = {ended(client, lead, "done", number)["worker"]: ended(client, lead, "done", number)["report"] for number in (1, 2, 3)}
        assert reports["horizon"].startswith("Report on: Do horizon") and reports["claude-code"] == "Claude did: Do claude-code"
        assert reports["hermes"] == "Hermes did it"
        eventually(lambda: words(client, lead)[-1].startswith("News: "))
        assert words(client, lead)[0] == "I started three threads."
        assert board_of(client, lead)["leader_label"] == "Claude Code"
        assert '"tool": "start_thread", "detail": "Part horizon"' in client.get(f"/api/runs/{run['id']}/events").text.replace('":"', '": "').replace('","', '", "')
    logged = calls()
    seen = next(item for item in logged if "tools" in item)
    assert seen["tools"] == ["start_thread", "message_thread", "read_thread", "stop_thread"]
    assert [item["thread"] for item in seen["started"]] == [1, 2, 3]
    assert all("error" in item for item in seen["wrong"])
    turns = [item for item in logged if "argv" in item and "--mcp-config" in item["argv"]]
    first, later = turns[0], turns[-1]
    assert first["argv"][first["argv"].index("--tools") + 1] == ""  # No tools of its own.
    assert "This is a lead chat" in first["guidance"]
    assert "--resume" not in first["argv"] and later["argv"][later["argv"].index("--resume") + 1] == "session-1"


def test_hermes_leads_and_goes_on_only_when_it_has_something_to_read(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "hermes", HERMES_LEAD + """
if "results, in order" in prompt: print("Thread 1 says it is all done.")
elif message.startswith("[Thread update]"): print("One moment."); ask(("read_thread", {"thread": 1}))
else: print("I start a thread."); ask(("start_thread", {"title": "Work", "task": "Do it", "worker": "horizon"}))
""")
    with serve(tmp_path, Team(starter())) as client:
        lead = lead_with(client, "hermes")
        tell(client, lead)
        ended(client, lead, "done")
        eventually(lambda: words(client, lead) == ["I start a thread.", "Thread 1 says it is all done."])
    turns = calls()
    assert len(turns) == 3  # The start needed no second run.
    assert all(turn["argv"][turn["argv"].index("-t") + 1] == "todo" for turn in turns)
    assert "Report on: Do it" in turns[2]["prompt"] and "--resume" in turns[2]["argv"]


def test_a_lead_that_changes_hands_gets_the_chat_so_far(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + 'reply("Claude here.")\n')
    with serve(tmp_path, Team(lambda *_: text("Horizon here."))) as client:
        lead = open_lead(client)
        tell(client, lead, "My colour is blue")
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "leader": "claude-code"})
        tell(client, lead, "Second")
        tell(client, lead, "Third")
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "leader": "horizon"})
        tell(client, lead, "Fourth")
        assert words(client, lead) == ["Horizon here.", "Claude here.", "Claude here.", "Horizon here."]
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "leader": "claude-code"})
        tell(client, lead, "Fifth")
    second, third, fifth = calls()
    assert "My colour is blue" in second["prompt"] and second["prompt"].count("Second") == 1
    assert "My colour is blue" not in third["prompt"] and "--resume" in third["argv"]
    assert "Fourth" in fifth["prompt"] and "--resume" not in fifth["argv"]


def test_a_lost_session_starts_a_new_one(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + """
if "--resume" in sys.argv: say(type="result", is_error=True, errors=["No conversation found with session ID"])
else: reply("Fine.")
""")
    with serve(tmp_path, Team(starter())) as client:
        lead = lead_with(client, "claude-code")
        tell(client, lead, "One")
        assert tell(client, lead, "Two")["run"]["status"] == "completed"
    assert "One" in calls()[-1]["prompt"] and len(calls()) == 3


def test_a_lead_at_its_usage_limit_answers_later(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + f"""
flag = pathlib.Path({str(tmp_path / "limited")!r})
if not flag.exists():
    flag.write_text("")
    say(type="rate_limit_event", rate_limit_info={{"status": "rejected", "resetsAt": time.time() + 1.5}})
    say(type="result", is_error=True, result="usage limit reached")
else: reply("Late: " + message)
""")
    with serve(tmp_path, Team(starter())) as client:
        lead = lead_with(client, "claude-code")
        assert tell(client, lead, "Hello there")["run"]["status"] == "failed"
        eventually(lambda: any("Late: " in item and "Hello there" in item for item in words(client, lead)))


def test_a_program_leading_goes_on_after_a_restart(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + f"""
flag = pathlib.Path({str(tmp_path / "begun")!r})
if not flag.exists(): flag.write_text(""); time.sleep(60)
reply("Back: " + message)
""")
    with serve(tmp_path, Team(starter())) as client:
        lead = lead_with(client, "claude-code")
        client.post(f"/api/conversations/{lead}/runs", json={"content": "Hello there"})
        eventually(lambda: (tmp_path / "begun").exists())
    with serve(tmp_path, Team(starter())) as client:
        eventually(lambda: any("Hello there" in item for item in words(client, lead)))
        time.sleep(0.3)
        assert len(words(client, lead)) == 1


def test_stopping_a_program_that_leads_stays_stopped(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + "log(up=1)\ntime.sleep(60)\n")
    with serve(tmp_path, Team(starter())) as client:
        lead = lead_with(client, "claude-code")
        run = client.post(f"/api/conversations/{lead}/runs", json={"content": "Hello"}).json()["run"]["id"]
        eventually(lambda: "up" in (tmp_path / "claude.log").read_text() if (tmp_path / "claude.log").exists() else False)
        assert client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "leader": "horizon"}).status_code == 422
        client.post(f"/api/runs/{run}/cancel")
        assert finish(client, run)["run"]["status"] == "cancelled"
        time.sleep(0.3)
        assert words(client, lead, "user") == ["Hello"]


def test_only_what_is_installed_can_lead(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        for leader in ("hermes", "someone"):
            assert client.put(f"/api/conversations/{ident}/lead", json={"enabled": True, "leader": leader}).status_code == 422
        assert client.get("/api/leads").json()["leads"] == []
