"""What the second round on the harness found in goals, lead chats, worker programs and the HTTP API (Dec 25)."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from horizon.errors import RunBusyError
from horizon.goals import Goals
from horizon.leads import RAN_OUT
from horizon.leadtools import CLAUDE as CLAUDE_CODE
from horizon.providers import ProviderError
from horizon.run_policy import RunPolicy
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

    briefs = []

    async def plan(_, __, brief):
        briefs.append(brief)
        if len(briefs) == 1:
            goals.update(goal["id"], status="paused", decided=True)
            goals.answer(goals.get(goal["id"]), allow=("web",))
        return {"steps": ["Write a.txt"], "left": ["Email it"]}
    driver._call = plan
    asyncio.run(driver.advance())
    assert not goals.steps(goal["id"])  # That plan did not know what the owner said.
    asyncio.run(driver.advance())
    assert [item["text"] for item in goals.steps(goal["id"])] == ["Write a.txt"] and briefs[1]["owner_answers"]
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


@pytest.mark.parametrize("kind, owner, allowed", (("access", True, False), ("start", False, False), ("steps", False, False), ("start", True, True), ("steps", True, True)))
def test_a_lead_cannot_give_the_permission_only_the_owner_can(tmp_path, kind, owner, allowed):
    it = goal_thread(tmp_path, waiting_for=kind)
    thread = it.leads.thread(it.thread["id"])
    if allowed:
        assert it.leads.send(thread, "Yes", owner=owner)["status"] == "working"
        return
    with pytest.raises(ValueError, match="decision"):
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


# What the stop and restart trial found with a real model

@pytest.mark.parametrize("files, status", ((30, "done"), (200, "failed")))
def test_a_thread_gets_more_calls_while_its_work_moves(tmp_path, files, status):
    left = iter(range(files))

    class Writer(Team):
        async def complete(self, messages, tools=None):
            self.spent = not tools
            return await super().complete(messages, tools)

    def work(*_):
        number = None if provider.spent else next(left, None)
        return text("All written.") if number is None else use("write_file", path=f"{number}.txt", content="x")
    provider = Writer(starter(), work)
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, status)
        assert thread["report"].endswith("All written.") and (RAN_OUT in thread["report"]) is (status == "failed")
        assert len(list((tmp_path / "chat").glob("[0-9]*.txt"))) == (files if status == "done" else 72)


def test_the_review_of_a_step_hears_that_its_calls_ran_out(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step, briefs = driver.runtime.ledger, goals.steps(goal["id"])[0], []
    assert driver._config(goal, step)["fixed_budgets"] == []
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {})["id"]
    driver.runtime._event(run, "tool_budget_exhausted", {"agent": None, "limit": 72})
    ledger.finish(run, "completed")
    goals.set_step(step["id"], status="running", run_id=run)

    async def review(_, __, brief):
        briefs.append(brief)
        return {"step_done": False, "next": ["Write the rest"]}
    driver._call = review
    asyncio.run(driver.advance())
    assert "used up its tool calls" in briefs[0]["outcome"]


# What Hermes found in the fixes above

def test_one_answer_never_replaces_another(tmp_path):
    goals, _, goal = driven(tmp_path, "")
    goals.update(goal["id"], status="waiting", waiting_for="access", question="May I?", decided=True)
    asked = goals.get(goal["id"])
    assert goals.answer(asked, "Yes", allow=("web",)) and goals.answer(asked, "Also", allow=("commands",)) is None
    now = goals.get(goal["id"])
    assert now["options"]["access"] == ["web"] and [item["answer"] for item in now["answers"]] == ["Yes"]


def test_a_review_made_before_the_owners_correction_is_made_again(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step, briefs = driver.runtime.ledger, goals.steps(goal["id"])[0], []
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {})["id"]
    ledger.finish(run, "completed")
    goals.set_step(step["id"], status="running", run_id=run)

    async def review(_, __, brief):
        briefs.append(brief)
        if len(briefs) == 1:
            goals.update(goal["id"], status="paused", decided=True)
            goals.answer(goals.get(goal["id"]), "Keep the draft")
            return {"step_done": True, "next": ["Replace the draft"]}
        return {"step_done": True, "next": ["Extend the draft"]}
    driver._call = review
    asyncio.run(driver.advance())
    assert [item["status"] for item in goals.steps(goal["id"])] == ["running"]
    asyncio.run(driver.advance())
    assert [item["text"] for item in goals.steps(goal["id"])] == ["Write a.txt", "Extend the draft"]


def test_a_check_from_before_the_owners_correction_does_not_end_the_goal(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, briefs = driver.runtime.ledger, []
    goals.plan(goal["id"], [])
    step = goals.add_check(goal["id"])
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Check", {"goal_answers": 0})["id"]
    driver.runtime._event(run, "message", {"role": "assistant", "content": "GOAL MET"})
    ledger.finish(run, "completed")
    goals.set_step(step["id"], status="running", run_id=run)
    goals.answer(goals.get(goal["id"]), "Make it blue")

    async def review(_, __, brief):
        briefs.append(brief)
        return {"next": ["Paint it blue"]}
    driver._call = review
    asyncio.run(driver.advance())
    assert goals.get(goal["id"])["status"] == "active" and "does not settle" in briefs[0]["report"]
    assert goals.steps(goal["id"])[-1]["text"] == "Paint it blue"


def test_a_question_is_saved_together_with_the_plan_it_belongs_to(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {})["id"]
    ledger.finish(run, "completed")
    goals.set_step(step["id"], status="running", run_id=run)
    seen, transaction = [], goals.store._transaction

    def watched(write):
        done = transaction(write)
        seen.append((goals.get(goal["id"])["status"], len(goals.steps(goal["id"]))))
        return done
    goals.store._transaction = watched

    async def review(*_):
        return {"step_done": True, "next": ["Send it"], "ask": "To whom?"}
    driver._call = review
    asyncio.run(driver.advance())
    assert ("active", 2) not in seen and seen[-1] == ("waiting", 2)


def test_a_late_answer_starts_no_work_beside_the_goal(tmp_path):
    it = goal_thread(tmp_path, waiting_for="answer")
    shown = it.leads.thread(it.thread["id"])
    it.goals.answer(it.goals.get(it.goal["id"]), "Blue")
    with pytest.raises(ValueError, match="moved on"):
        it.leads.send(shown, "Red")
    assert it.leads.thread(it.thread["id"])["message"] is None


def test_an_answer_does_not_reach_another_goal(tmp_path):
    it = goal_thread(tmp_path, waiting_for="answer")
    it.goals.update(it.goal["id"], status="stopped", decided=True)
    it.leads.goal_stopped(it.thread["conversation_id"])
    other = it.goals.create("Another", "ollama", "test-model", conversation_id=it.thread["conversation_id"])
    it.goals.update(other["id"], status="waiting", waiting_for="answer", question="How many?", decided=True)
    with pytest.raises(ValueError, match="moved on"):
        it.leads.send(it.leads.thread(it.thread["id"]), "Blue")
    assert it.goals.get(other["id"])["status"] == "waiting"


def test_a_lead_does_not_undo_the_owners_pause(tmp_path):
    it = goal_thread(tmp_path)
    it.goals.update(it.goal["id"], status="paused", decided=True)
    it.supervisor._settle(it.leads.thread(it.thread["id"]))
    thread = it.leads.thread(it.thread["id"])
    with pytest.raises(ValueError, match="decision"):
        it.leads.send(thread, "Go on", owner=False)
    assert it.goals.get(it.goal["id"])["status"] == "paused"
    assert it.leads.send(thread, "Go on")["status"] == "working"


def test_a_goal_stopped_while_its_question_is_read_leaves_no_question(tmp_path):
    it = goal_thread(tmp_path)
    it.goals.update(it.goal["id"], status="waiting", waiting_for="answer", question="Which colour?", decided=True)
    stale = it.goals.get(it.goal["id"])
    it.goals.update(it.goal["id"], status="stopped", question=None, decided=True)
    read, it.goals.open_in = it.goals.open_in, lambda _: stale
    it.supervisor._settle(it.leads.thread(it.thread["id"]))
    assert it.leads.thread(it.thread["id"])["status"] == "working"
    it.goals.open_in = read
    it.supervisor._settle(it.leads.thread(it.thread["id"]))
    assert it.leads.thread(it.thread["id"])["status"] == "stopped"


def test_settling_old_work_keeps_a_message_that_waits(tmp_path):
    leads, supervisor, _, thread = offline(tmp_path)
    ran(leads, thread, "completed")
    old = leads.thread(thread["id"])
    leads.stop(old)
    leads.send(leads.thread(thread["id"]), "Do this instead")
    supervisor._settle(old)
    now = leads.thread(thread["id"])
    assert (now["status"], now["message"]) == ("queued", "Do this instead")
    supervisor._end({**now, "message_id": "older"}, "failed", "x", only=("queued",), queued="older")
    assert leads.thread(thread["id"])["status"] == "queued"


def test_a_program_that_began_is_not_run_again(tmp_path, monkeypatch):
    script = CLAUDE_START + "if '--resume' in sys.argv:\n    print('session not found', file=sys.stderr); sys.exit(1)\n" \
        + 'say(type="result", is_error=False, result="ok")\n'
    calls = add_program(monkeypatch, tmp_path, "claude", script)
    with serve(tmp_path, Team(starter(worker=CLAUDE_CODE))) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        client.post(f"/api/threads/{thread['id']}/message", json={"text": "More"})
        ended(client, lead, "failed")
        assert len(calls()) == 2


def test_an_older_database_gets_the_new_column(tmp_path):
    goals, _, goal = driven(tmp_path, "")
    with goals.store._connection() as conn:
        conn.execute("ALTER TABLE goals DROP COLUMN revision")
    assert Goals(goals.store).get(goal["id"])["revision"] == 0


@pytest.mark.parametrize("agent, status", (("helper 1", "done"), (None, "failed")))
def test_a_helper_that_used_its_calls_does_not_fail_the_thread(tmp_path, agent, status):
    leads, supervisor, _, thread = offline(tmp_path)
    run = ran(leads, thread, "completed")
    leads.runtime._event(run, "tool_budget_exhausted", {"agent": agent, "limit": 10})
    supervisor._settle(leads.thread(thread["id"]))
    assert leads.thread(thread["id"])["status"] == status


# What Hermes found in the fixes above

def cancelled(store, run):
    with store._connection() as conn:
        return conn.execute("SELECT 1 FROM run_cancellations WHERE run_id=?", (run,)).fetchone() is not None


@pytest.mark.parametrize("tool, patch, enough", (("apply_patch", "*** Update File: a.txt", False),
                                                 ("apply_patch", "*** Delete File: a.txt", True), ("delete_file", "", True)))
def test_a_list_of_files_does_not_prove_an_edit(tmp_path, tool, patch, enough):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]

    def used(run, name, **args):
        ledger.finish_step(ledger.begin_step(run, "tool", name, None, args, mutates=False), "succeeded", {})
    work = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {})["id"]
    used(work, tool, patch=patch)
    ledger.finish(work, "completed")
    goals.set_step(step["id"], run_id=work, status="done")
    check = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Check", {})["id"]
    used(check, "list_files")
    assert driver._looked(goal, check) is enough


def test_an_answer_names_the_question_it_was_written_under(tmp_path):
    it = goal_thread(tmp_path, waiting_for="answer")
    with pytest.raises(ValueError, match="moved on"):
        it.leads.send(it.leads.thread(it.thread["id"]), "Blue", shown="How many?")
    assert it.goals.get(it.goal["id"])["status"] == "waiting"
    it.leads.send(it.leads.thread(it.thread["id"]), "Blue", shown="Which colour?")
    assert it.goals.get(it.goal["id"])["answers"][0]["answer"] == "Blue"


def test_an_answer_to_a_stopped_goal_starts_no_new_work(tmp_path):
    it = goal_thread(tmp_path, waiting_for="answer")
    it.goals.update(it.goal["id"], status="stopped", question=None, decided=True)
    it.leads.goal_stopped(it.thread["conversation_id"])
    with pytest.raises(ValueError, match="moved on"):
        it.leads.send(it.leads.thread(it.thread["id"]), "Blue", shown="Which colour?")
    assert it.leads.thread(it.thread["id"])["message"] is None


def test_the_goal_api_refuses_a_decision_about_an_older_question(tmp_path):
    with serve(tmp_path, ScriptedProvider(lambda *_: text("ok"))) as client:
        goals = client.app.state.runtime.goals
        goal = goals.create("Do it", "ollama", "test-model")
        goals.update(goal["id"], status="waiting", waiting_for="answer", question="Which colour?", decided=True)
        shown = next(item for item in client.get("/api/goals").json()["goals"] if item["id"] == goal["id"])["revision"]
        goals.update(goal["id"], question="How many?", decided=True)
        for action, sent in (("answer", {"text": "Blue"}), ("resume", {})):
            assert client.post(f"/api/goals/{goal['id']}/{action}", json={**sent, "revision": shown}).status_code == 409
        assert goals.get(goal["id"])["answers"] == []
        assert client.post(f"/api/goals/{goal['id']}/answer", json={"text": "Two", "revision": shown + 1}).status_code == 200


def test_a_driver_that_lost_its_place_writes_nothing(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    with goals.store._connection() as conn:
        conn.execute("DELETE FROM goal_driver")
        conn.execute("INSERT INTO goal_driver VALUES(1,'other',?)", (9e12,))
    assert goals.update(goal["id"], driver=driver.owner, note="old") is None
    assert goals.update(goal["id"], driver="other", note="new")["note"] == "new"
    with pytest.raises(RunBusyError):
        asyncio.run(driver._start(goals.get(goal["id"]), goals.steps(goal["id"])[0]))
    assert not goals.store.runs(goal["conversation_id"])


def test_a_step_that_another_plan_replaced_does_not_start(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    step = goals.steps(goal["id"])[0]
    goals.plan(goal["id"], ["Something else"])
    with pytest.raises(RunBusyError):
        asyncio.run(driver._start(goals.get(goal["id"]), step))
    assert not goals.store.runs(goal["conversation_id"])


def test_a_stopped_step_does_not_pause_a_goal_that_the_owner_resumed(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {"goal_revision": 0})["id"]
    ledger.finish(run, "cancelled")
    goals.set_step(step["id"], status="running", run_id=run)
    goals.update(goal["id"], status="active", decided=True)

    async def plan(*_):
        return {"next": ["Write a.txt"]}
    driver._call = plan
    asyncio.run(driver._settle(goals.get(goal["id"]), goals.steps(goal["id"])[0], ledger.store.get_run(run)))
    assert goals.get(goal["id"])["status"] == "active"
    assert next(item for item in goals.steps(goal["id"]) if item["run_id"] == run)["status"] == "stopped"


def test_a_stop_that_was_cut_short_is_made_good(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {})["id"]
    goals.set_step(step["id"], status="running", run_id=run)
    goals.update(goal["id"], status="stopped", decided=True)
    asyncio.run(driver._stop_steps())
    assert goals.steps(goal["id"])[0]["status"] == "stopped" and not goals.cut_off()
    assert cancelled(goals.store, run)


def test_stopping_a_thread_spares_the_work_that_replaced_it(tmp_path):
    leads, _, _, thread = offline(tmp_path)
    ran(leads, thread, "completed")
    update, new = leads._update, []

    def then_new_work(*args, **changes):
        done = update(*args, **changes)
        if changes.get("status") == "stopped" and not new:
            new.append(leads.runtime.ledger.start(thread["conversation_id"], "ollama", "test-model", "chat", "New", {})["id"])
        return done
    leads._update = then_new_work
    leads.stop(leads.thread(thread["id"]))
    assert not cancelled(leads.store, new[0])


def test_a_second_question_reaches_the_board(tmp_path):
    it = goal_thread(tmp_path, waiting_for="answer")
    it.goals.update(it.goal["id"], question="How many?", decided=True)
    asyncio.run(it.supervisor.advance())
    assert it.leads.thread(it.thread["id"])["question"] == "How many?"


def test_a_goal_stopped_before_its_first_step_leaves_no_question(tmp_path):
    leads, supervisor, _, thread = offline(tmp_path)
    goals = leads.runtime.goals = Goals(leads.store)
    run = ran(leads, thread, "completed")
    goal = goals.create("Do it", "ollama", "test-model", conversation_id=thread["conversation_id"])
    leads.runtime._event(run, "message", {"role": "assistant", "content": "Which colour?"})
    goals.update(goal["id"], status="stopped", decided=True)
    supervisor._settle(leads.thread(thread["id"]))
    assert leads.thread(thread["id"])["status"] == "stopped"


def test_a_message_with_a_limit_does_not_take_waiting_work_along(tmp_path):
    leads, _, _, thread = offline(tmp_path)
    with pytest.raises(ValueError, match="still waits to start"):
        leads.launch(thread, "How far are you?", request_id="r", owner=True, without=("allow_writes",))
    assert leads.thread(thread["id"])["message"] == "Do it"


def test_a_step_of_a_goal_is_not_resumed_beside_the_goal(tmp_path):
    with serve(tmp_path, ScriptedProvider(lambda *_: text("ok"))) as client:
        runtime = client.app.state.runtime
        goal = runtime.goals.create("Do it", "ollama", "test-model")
        runtime.goals.update(goal["id"], status="paused", decided=True)
        run = runtime.ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {"goal_id": goal["id"]})["id"]
        runtime.ledger.finish(run, "interrupted")
        reply = client.post(f"/api/runs/{run}/resume")
        assert reply.status_code == 409 and "step of a goal" in reply.text


def test_an_automatic_run_cannot_answer_for_the_owner(tmp_path):
    it = goal_thread(tmp_path, waiting_for="steps")
    runtime = it.leads.runtime
    run = runtime.ledger.start(it.thread["conversation_id"], "ollama", "test-model", "chat", "Go on", {})["id"]
    config = {"_policy": RunPolicy.CONVERSATION}
    assert runtime._goal_schema(run, config, True)
    assert runtime._goal_schema(run, {**config, "automatic": True}, True) is None


def test_the_goal_comes_before_what_a_small_model_can_lose(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    seen = {}

    async def loop(run_id, conversation_id, provider, context, **_):
        seen["text"] = next(item["content"] for item in context if item["role"] == "developer")
        return "ok"
    driver.runtime._agent_loop = loop
    run = driver.runtime.ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Work", {})["id"]
    asyncio.run(driver.runtime._run_chat(run, goal["conversation_id"], "Work", None, {
        "goal_context": "THE GOAL", "instructions": "THE PROFILE", "budgets": {"tool_calls": 1, "context_chars": 20_000},
        "_policy": RunPolicy.CONVERSATION}, None))
    assert seen["text"].index("THE GOAL") < seen["text"].index("THE PROFILE")
