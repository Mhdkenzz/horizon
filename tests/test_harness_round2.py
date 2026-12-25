"""What the second round on the harness found in goals, lead chats, worker programs and the HTTP API (Dec 25)."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from horizon.leadtools import CLAUDE as CLAUDE_CODE
from horizon.providers import ProviderError
from horizon.workers import _SESSION, without_check

from test_ade import ScriptedProvider, application, text, use
from test_goals import driven
from test_goals import _quick as _quick_goals  # noqa: F401  (fixture)
from test_leads import CLAUDE as CLAUDE_START
from test_leads import CLAUDE_DONE, Team, add_program, ended, eventually, offline, open_lead, ran, serve, starter, tell, words
from test_leads import _quick  # noqa: F401  (fixture)


# Goals

def test_access_allowed_while_the_model_thinks_is_kept(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    goals.plan(goal["id"], [])

    async def plan(*_):
        goals.update(goal["id"], status="paused")
        goals.answer(goals.get(goal["id"]), allow=("web",))
        return {"steps": ["Write a.txt"], "left": ["Email it"]}
    driver._call = plan
    asyncio.run(driver.advance())
    assert goals.get(goal["id"])["options"] == {"access": ["web"], "left": ["Email it"]}


def test_a_crash_while_a_step_is_closed_loses_no_work(tmp_path):
    goals, _, goal = driven(tmp_path, "")
    step = goals.steps(goal["id"])[0]
    goals.set_step(step["id"], status="running")
    with goals.store._connection() as conn:
        conn.execute("CREATE TRIGGER crash BEFORE INSERT ON goal_steps BEGIN SELECT RAISE(ABORT,'crash'); END")
    with pytest.raises(sqlite3.Error):
        goals.again(step, "interrupted")
    assert [item["status"] for item in goals.steps(goal["id"])] == ["running"]  # It is settled again next time.


def test_a_check_must_open_files_that_a_patch_changed(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]
    work = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {})["id"]
    ledger.finish_step(ledger.begin_step(work, "tool", "apply_patch", None, {}, mutates=True), "succeeded", {})
    ledger.finish(work, "completed")
    goals.set_step(step["id"], run_id=work, status="done")
    check = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Check", {})["id"]
    assert not driver._looked(goal, check)


def test_steps_see_a_long_goal_and_a_long_answer_whole(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    long = goals.create("Write it. " + "x" * 12_000 + " Use blue.", "ollama", "test-model")
    long = goals.answer(long, "y" * 3_000 + " Not red.")
    shown = driver._config(long, {"id": "s", "kind": "work", "text": "Write"})["goal_context"]
    assert "Use blue." in shown and "Not red." in shown
    assert driver._brief(long)["goal"].endswith("Use blue.")


# Lead chats

def goal_thread(tmp_path, **ask):
    """A thread whose goal waits, with the goal's own run as its latest."""
    leads, supervisor, lead, thread = offline(tmp_path)
    from horizon.goals import Goals
    goals = leads.runtime.goals = Goals(leads.store)
    goal = goals.create("Do it", "ollama", "test-model", conversation_id=thread["conversation_id"])
    run = ran(leads, thread, "completed", goal_id=goal["id"])
    if ask:
        goals.update(goal["id"], status="waiting", question="Which colour?", **ask)
        supervisor._settle(leads.thread(thread["id"]))
        assert leads.thread(thread["id"])["status"] == "needs_you"
    return SimpleNamespace(leads=leads, supervisor=supervisor, goals=goals, goal=goal, thread=thread, run=run, lead=lead)


def test_a_message_to_a_thread_answers_its_goal(tmp_path):
    it = goal_thread(tmp_path, waiting_for="answer")
    woken = []
    it.leads.goal_answered = lambda: woken.append(1)
    assert it.leads.send(it.leads.thread(it.thread["id"]), "Blue", owner=False)["status"] == "working"
    goal = it.goals.get(it.goal["id"])
    assert goal["status"] == "active" and goal["answers"] == [{"question": "Which colour?", "answer": "Blue"}] and woken


@pytest.mark.parametrize("kind, owner, allowed", (("access", True, False), ("start", False, False), ("start", True, True)))
def test_a_lead_cannot_give_the_permission_only_the_owner_can(tmp_path, kind, owner, allowed):
    it = goal_thread(tmp_path, waiting_for=kind)
    thread = it.leads.thread(it.thread["id"])
    if allowed:
        assert it.leads.send(thread, "Yes", owner=owner)["status"] == "working"
        return
    with pytest.raises(ValueError, match="permission"):
        it.leads.send(thread, "Yes", owner=owner)
    assert it.goals.get(it.goal["id"])["status"] == "waiting" and it.leads.thread(thread["id"])["status"] == "needs_you"


def test_a_goal_stopped_between_steps_is_not_reported_as_done(tmp_path):
    it = goal_thread(tmp_path)
    it.goals.update(it.goal["id"], status="stopped")
    it.supervisor._settle(it.leads.thread(it.thread["id"]))
    assert it.leads.thread(it.thread["id"])["status"] == "stopped"


def test_stopping_a_goal_that_asks_stops_its_thread(tmp_path):
    def work(message, turn, _):
        return use("start_goal", goal="Do it") if turn == 0 else text("It goes on.")

    class Asks(Team):
        async def complete(self, messages, tools=None):
            if messages[0]["content"].startswith("You plan work"):
                return text(json.dumps({"steps": [], "ask": "Which colour?"}))
            return await super().complete(messages, tools)
    with serve(tmp_path, Asks(starter(), work)) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "needs_you")
        goal = next(item for item in client.get("/api/goals").json()["goals"] if item["conversation_id"] == thread["conversation_id"])
        assert client.post(f"/api/goals/{goal['id']}/stop").status_code == 200
        assert ended(client, lead, "stopped")["question"] is None


def test_one_broken_thread_does_not_hold_up_the_others(tmp_path):
    leads, supervisor, lead, first = offline(tmp_path)
    second = leads.create(lead, "Second", worker="horizon", provider="ollama", model="test-model")
    for thread in (first, second):
        ran(leads, thread, "completed")
    settle = supervisor._settle

    def broken(thread):
        if thread["id"] == first["id"]:
            raise KeyError("broken")
        settle(thread)
    supervisor._settle, supervisor._tell = broken, lambda _: None
    asyncio.run(supervisor.advance())
    assert [leads.thread(item["id"])["status"] for item in (first, second)] == ["working", "done"]


@pytest.mark.parametrize("note", ("Horizon ran `pytest -q`: it passes.",
                                  "Horizon found no test command it can run here, so these changes are not tested."))
def test_a_question_does_not_swallow_the_check_that_follows_it(tmp_path, note):
    leads, supervisor, _, thread = offline(tmp_path, CLAUDE_CODE)
    ran(leads, thread, "completed")
    leads.store.add_message(thread["conversation_id"], "assistant", f"Done.\n\nQuestion for the user: Which colour?\n\n{note}")
    supervisor._settle(leads.thread(thread["id"]))
    thread = leads.thread(thread["id"])
    assert thread["question"] == "Which colour?" and thread["report"].endswith(note)
    assert without_check(f"Which colour?\n\n{note}") == "Which colour?"


# Worker programs

def test_a_report_line_is_not_taken_for_a_session():
    assert _SESSION.findall("Session: Monday at 3\nsession:\nfoo1234\nSession: Monday") == []
    assert _SESSION.findall("session_id: 20261224_101010_ab12cd\n") == ["20261224_101010_ab12cd"]
    assert _SESSION.findall("Session: 0b0e9c1e-1f1d-4c5e-9a51-1c7a3c7f0a11\r\n") == ["0b0e9c1e-1f1d-4c5e-9a51-1c7a3c7f0a11"]


def test_a_thread_goes_on_when_its_program_lost_the_session(tmp_path, monkeypatch):
    lost = "import sys\nif '--resume' in sys.argv:\n    sys.stdin.read(); print('No conversation found with session ID: session-1', file=sys.stderr); sys.exit(1)\n"
    calls = add_program(monkeypatch, tmp_path, "claude", lost + CLAUDE_DONE)
    with serve(tmp_path, Team(starter(worker=CLAUDE_CODE, task="Paint the door"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        assert client.post(f"/api/threads/{thread['id']}/message", json={"text": "Now the wall"}).status_code == 200
        eventually(lambda: len(calls()) == 2)
        ended(client, lead, "done")
    prompt = calls()[-1]["prompt"]
    assert "Paint the door" in prompt and prompt.endswith("Your task now:\nNow the wall")


def test_a_thread_that_fails_for_another_reason_is_not_run_twice(tmp_path, monkeypatch):
    script = CLAUDE_START + "if '--resume' in sys.argv:\n    print('Disk is full', file=sys.stderr); sys.exit(1)\n" \
        + 'say(type="result", is_error=False, result="ok")\n'
    calls = add_program(monkeypatch, tmp_path, "claude", script)
    with serve(tmp_path, Team(starter(worker=CLAUDE_CODE))) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        client.post(f"/api/threads/{thread['id']}/message", json={"text": "More"})
        ended(client, lead, "failed")
        assert len(calls()) == 2


# The API

def test_wrong_types_are_refused(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        for field in ({"worker": []}, {"worker": {}}, {"repository": ["x"]}):
            assert client.post(f"/api/conversations/{lead}/threads", json={"task": "x", **field}).status_code == 422
        assert client.post("/api/goals", json={"text": "x", "access": [[]]}).status_code == 422


def test_a_provider_that_cannot_start_a_thread_is_not_a_server_error(tmp_path, monkeypatch):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")

        def refuse(*_, **__):
            raise ProviderError("The model is gone")
        monkeypatch.setattr(client.app.state.runtime, "start", refuse)
        response = client.post(f"/api/conversations/{thread['conversation_id']}/runs", json={"content": "More"})
        assert (response.status_code, response.json()["detail"]) == (503, "The model is gone")


def test_a_thread_keeps_to_the_run_the_page_continues(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        ident = ended(client, lead, "done")["conversation_id"]
        old = client.get(f"/api/conversations/{ident}").json()["runs"][-1]["id"]
        tell(client, ident, "More")
        request = {"content": "Continue", "request_id": "0b0e9c1e-1f1d-4c5e-9a51-1c7a3c7f0a11", "expected_run_id": old}
        response = client.post(f"/api/conversations/{ident}/runs", json=request)
        assert response.status_code == 422 and "newer run" in response.json()["detail"]
        assert words(client, ident, "user") == ["Do it", "More"]


@pytest.mark.parametrize("error, status", (("database is locked", 503), ("no such table: runs", 500)))
def test_a_busy_database_asks_to_try_again(tmp_path, monkeypatch, error, status):
    with TestClient(application(tmp_path, ScriptedProvider(lambda *_: text())), base_url="http://127.0.0.1",
                    raise_server_exceptions=False) as client:
        def fail(*_):
            raise sqlite3.OperationalError(error)
        monkeypatch.setattr(client.app.state.ledger, "detail", fail)
        response = client.get("/api/runs/0b0e9c1e-1f1d-4c5e-9a51-1c7a3c7f0a11")
        assert response.status_code == status
        if status == 503:
            assert "Try again" in response.json()["detail"] and response.headers["retry-after"] == "1"
