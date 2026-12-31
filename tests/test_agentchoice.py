"""Which agent works in lead chats and their threads: the start, the owner's choice, and who stands in."""

import json
import pathlib
import time

import pytest

from horizon import agentchoice, leads as lead_work, workers
from horizon.errors import RunBusyError
from test_ade import text, use
from test_leads import (CLAUDE_DONE, Team, _quick, add_program, board_of, ended, eventually,  # noqa: F401
                        lead_with, offline, serve, starter, tell, threads, words)

HERMES = """
import pathlib
at = sys.argv.index("--query-file")
prompt = pathlib.Path(sys.argv[at + 1]).read_text()
log(argv=sys.argv[1:], prompt=prompt)
"""
HERMES_DONE = HERMES + 'print("Hermes did: " + prompt.rpartition("\\n\\n")[2])\n'


@pytest.fixture(autouse=True)
def _own_hermes(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    monkeypatch.delenv("HORIZON_HERMES_MODEL", raising=False)
    monkeypatch.delenv("HORIZON_CLAUDE_MODEL", raising=False)


def new_lead(client, **choice):
    ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    response = client.put(f"/api/conversations/{ident}/lead", json={"enabled": True, **({"choice": choice} if choice else {})})
    assert response.status_code == 200, response.text
    return ident


def start(client, lead, task="Do it", **data):
    response = client.post(f"/api/conversations/{lead}/threads", json={"task": task, **data})
    return response.json()["thread"] if response.status_code == 200 else response


def flags(call):
    argv = call["argv"]
    return {name: argv[argv.index(name) + 1] for name in ("--provider", "-m", "--reasoning", "--model", "--effort") if name in argv}


SOL = {"--provider": "openai-codex", "-m": "gpt-6.2-sol", "--reasoning": "high"}


def test_a_new_lead_and_its_threads_start_on_hermes_with_gpt_sol(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "hermes", HERMES + """
if "This is a lead chat" in prompt and "Please get" in prompt.rpartition("The message to answer:")[2]:
    print('On it.\\n```horizon\\n{"tool": "start_thread", "arguments": {"title": "Do it", "task": "Do the thing"}}\\n```')
else: print("Done.")
""")
    with serve(tmp_path, Team(starter())) as client:
        lead = new_lead(client)
        choice = board_of(client, lead)["choice"]
        assert (choice["agent"], choice["model"], choice["effort"], choice["fallback"]) == ("hermes", "openai-codex:gpt-6.2-sol", "high", "auto")
        assert choice["model_label"] == "GPT 6.2 Sol"
        tell(client, lead)
        assert ended(client, lead, "done")["worker"] == "hermes"
    assert len(calls()) >= 2 and all(flags(call) == SOL for call in calls())


def test_the_last_choice_is_remembered_for_leads_and_per_project(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "hermes", HERMES_DONE)
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter())) as client:
        new_lead(client, agent="claude-code", model="opus", effort="max", fallback="none")
        lead = new_lead(client)
        assert board_of(client, lead)["choice"] | {"model_label": ""} == {
            "agent": "claude-code", "model": "opus", "effort": "max", "fallback": "none", "model_label": ""}
        assert start(client, lead)["worker"] == "hermes"  # What leads is no choice for the threads.
        start(client, lead, choice={"agent": "claude-code", "model": "sonnet", "effort": "low"})
        assert start(client, lead)["worker"] == "claude-code"
        ended(client, lead, "done", 3)
        remembered = client.get("/api/workers").json()["remembered"]
        assert remembered["lead"]["model"] == "opus" and remembered["thread:"]["model"] == "sonnet"
    did = [flags(call) for call in calls() if "This is a lead chat" not in " ".join(call["argv"])]
    assert did == [{"--model": "sonnet", "--effort": "low"}] * 2


def test_a_missing_hermes_is_said_and_another_agent_stands_in(tmp_path, monkeypatch):
    def lead_says(message, turn, _):
        return text("Started.") if turn or message.startswith("[") else use("start_thread", title="Do it", task="Do it")
    with serve(tmp_path, Team(lead_says)) as client:
        lead = new_lead(client)
        shown = board_of(client, lead)
        assert shown["why"] == "Hermes is not installed on this computer" and shown["stand_in"] == "Horizon"
        tell(client, lead)
        thread = ended(client, lead, "done")
        assert thread["worker"] == "horizon" and thread["swapped"] == "Hermes is not installed on this computer. Horizon took over."


def test_without_a_stand_in_the_owner_is_asked_to_choose(tmp_path, monkeypatch):
    with serve(tmp_path, Team(starter())) as client:
        lead = new_lead(client, agent="hermes", fallback="none")
        response = client.post(f"/api/conversations/{lead}/runs", json={"content": "Hello"})
        assert response.status_code == 422 and "Hermes is not available on this computer. Choose another agent" in response.text
        refused = start(client, lead, choice={"agent": "hermes", "fallback": "none"})
        assert refused.status_code == 422 and "Choose another agent" in refused.text
        assert client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "choice": {"agent": "horizon"}}).status_code == 200
        assert tell(client, lead, "Hello")["run"]["status"] == "completed"


def test_a_model_hermes_does_not_have_is_said(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "hermes", HERMES_DONE)
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "provider_models_cache.json").write_text(json.dumps({"openai-codex": {"models": ["gpt-6-luna"]}, "custom:x": {"models": ["y"]}}))
    with serve(tmp_path, Team(starter())) as client:
        lead = new_lead(client)
        assert board_of(client, lead)["why"] == "GPT 6.2 Sol is not among the models Hermes has from openai-codex"
        hermes = next(item for item in client.get("/api/workers").json()["agents"] if item["id"] == "hermes")
        assert [item["id"] for item in hermes["models"]] == ["openai-codex:gpt-6.2-sol", "openai-codex:gpt-6-luna", "default"]
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "choice": {"agent": "hermes", "model": "openai-codex:gpt-6-luna"}})
        assert board_of(client, lead)["why"] is None


LIMITED = HERMES + 'sys.stderr.write("You have hit your usage limit"); sys.exit(1)\n'


def test_a_usage_limit_hands_the_thread_and_the_lead_to_the_next_agent(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "hermes", LIMITED)
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter())) as client:
        lead = new_lead(client)
        start(client, lead, "Count the files")
        thread = ended(client, lead, "done")
        assert thread["worker"] == "claude-code" and "Count the files" in thread["report"]
        assert thread["swapped"].startswith("Hermes has reached its usage limit") and thread["swapped"].endswith("Claude Code took over.")
        assert board_of(client, lead)["stand_in"] == "Claude Code"


def test_a_lead_nobody_is_signed_in_to_is_answered_by_the_stand_in(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "hermes", HERMES + 'print("Error: not logged in. Run hermes login"); sys.exit(1)\n')
    with serve(tmp_path, Team(lambda message, *_: text("Horizon heard: " + message))) as client:
        lead = new_lead(client)
        assert tell(client, lead, "Hello there")["run"]["status"] == "failed"
        eventually(lambda: any("Horizon heard: " in item and "Hello there" in item for item in words(client, lead)))
        assert "not logged in" in board_of(client, lead)["why"]
        assert len(calls()) == 1
        # Choosing it again, after signing in, tries it at once.
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "choice": {"agent": "hermes"}})
        assert board_of(client, lead)["why"] is None


def test_a_worker_asked_for_by_name_is_not_replaced(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "hermes", LIMITED)
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter(worker="hermes"))) as client:
        lead = lead_with(client, "horizon")
        tell(client, lead)
        thread = eventually(lambda: next((item for item in threads(client, lead) if "usage limit" in (item["note"] or "")), None))
        assert (thread["worker"], thread["status"]) == ("hermes", "queued")
        # The owner can still give it to someone else.
        assert client.post(f"/api/threads/{thread['id']}/agent", json={"agent": "claude-code"}).status_code == 200
        assert ended(client, lead, "done")["worker"] == "claude-code"


def test_another_agent_is_told_what_the_thread_did_so_far(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "hermes", HERMES + 'print("The answer is 42. session_id: abc123")\n')
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_DONE)
    with serve(tmp_path, Team(starter())) as client:
        lead = new_lead(client)
        thread = start(client, lead, "Find the answer")
        ended(client, lead, "done")
        client.post(f"/api/threads/{thread['id']}/agent", json={"agent": "claude-code", "effort": "xhigh"})
        client.post(f"/api/threads/{thread['id']}/message", json={"text": "Now double it"})
        eventually(calls)
        ended(client, lead, "done")
    assert "The answer is 42" in calls()[0]["prompt"] and calls()[0]["prompt"].endswith("Now double it")
    assert "--resume" not in calls()[0]["argv"] and flags(calls()[0]) == {"--effort": "xhigh"}


@pytest.mark.parametrize("choice", [
    {"agent": "gemini"}, {"agent": "hermes", "model": "-x:y"}, {"agent": "hermes", "model": "gpt"}, {"agent": "hermes", "effort": "huge"},
    {"agent": "horizon", "effort": "high"}, {"agent": "hermes", "fallback": "hermes"}, {"agent": "claude-code", "model": "a b"}, {"effort": "low"}])
def test_a_choice_that_makes_no_sense_is_refused(choice):
    with pytest.raises(ValueError):
        agentchoice.checked(choice)


@pytest.mark.parametrize("model,name", [("openai-codex:gpt-6.2-sol", "GPT 6.2 Sol"), ("anthropic:claude-opus-5-6", "Claude Opus 5.6"),
                                        ("openrouter:openai/gpt-6-luna", "GPT 6 Luna"), ("sonnet", "Sonnet"), ("default", "Its own default")])
def test_models_have_readable_names(model, name):
    assert agentchoice.model_name(model) == name


@pytest.mark.parametrize("error,yes", [
    ("Not logged in · Please run /login", True), ("API Error: 401 unauthorized", True), ("The model gpt-9 does not exist", True),
    ("No inference provider credentials found", True), ("The tests failed", False), ("I could not find the file", False)])
def test_only_errors_about_the_program_itself_call_for_another_agent(error, yes):
    assert workers.unavailable(error) is yes


def test_old_lead_chats_keep_who_leads_and_get_no_stand_in(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "hermes", HERMES_DONE)
    with serve(tmp_path, Team(starter())) as client:
        leads, lead = client.app.state.runtime.leads, new_lead(client)
        leads._write("UPDATE lead_chats SET model=NULL,effort=NULL,fallback=NULL")
        tell(client, lead, "Hello")
        leads.hold_worker("hermes", time.time() + 60)
        row = leads.ready(leads.lead(lead))
        assert row["leader"] == "hermes" and "usage limit" in row["why"] and lead_work.HORIZON == agentchoice.HORIZON


NOT_SIGNED_IN = HERMES + 'print("Error: not logged in. Run hermes login"); sys.exit(1)\n'


def test_the_agent_chosen_after_a_failure_answers_the_message(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "hermes", NOT_SIGNED_IN)
    with serve(tmp_path, Team(lambda message, *_: text("Horizon heard: " + message))) as client:
        lead = new_lead(client, agent="hermes", fallback="none")
        assert tell(client, lead, "Hello there")["run"]["status"] == "failed"
        assert board_of(client, lead)["unanswered"] is True
        client.put(f"/api/conversations/{lead}/lead", json={"enabled": True, "choice": {"agent": "horizon"}})
        eventually(lambda: any("Horizon heard: " in item and "Hello there" in item for item in words(client, lead)))
        assert board_of(client, lead)["unanswered"] is False


def test_the_programs_own_effort_can_be_chosen():
    assert agentchoice.checked({"agent": "hermes"})["effort"] == "high"
    assert agentchoice.checked({"agent": "hermes", "effort": None})["effort"] is None


def test_a_projects_choice_stays_when_another_project_gets_the_same_name(tmp_path):
    leads, *_ = offline(tmp_path)
    names = {"shop": {"id": "one"}}
    leads.runtime._repository_names = lambda: names
    leads.choices.remember(leads.scope("shop"), agentchoice.for_agent("horizon"))
    names = {"/a/shop": {"id": "one"}, "/b/shop": {"id": "two"}}
    assert leads.choices.of(leads.scope("/a/shop"))["agent"] == "horizon" and leads.choices.of(leads.scope("/b/shop"))["agent"] == "hermes"
    assert set(leads.remembered()) == {"thread:/a/shop"}


def test_horizon_without_a_model_lets_another_agent_lead(tmp_path, monkeypatch):
    leads, _, lead, _ = offline(tmp_path)
    monkeypatch.setattr(agentchoice, "problem", lambda *_: None)
    leads.switch(lead, True, choice=agentchoice.for_agent("horizon"))
    assert leads.ready(leads.lead(lead))["leader"] == "horizon"
    leads.own_model = lambda _: {}
    assert (now := leads.ready(leads.lead(lead)))["leader"] == "claude-code" and now["why"] == "Horizon has no model that is ready"


def test_a_session_stays_with_the_program_it_belongs_to(tmp_path, monkeypatch):
    leads, _, _, thread = offline(tmp_path, "hermes")
    run = leads.runtime.ledger.start(thread["conversation_id"], "hermes", "default", "chat", "Do it", {})["id"]
    stale = leads.thread(thread["id"])
    leads.assign(stale, agentchoice.for_agent("claude-code"))
    leads.note_session(thread["conversation_id"], "a Hermes session")
    assert leads.thread(thread["id"])["session"] is None
    leads.runtime.ledger.finish(run, "failed")
    begun = {}
    monkeypatch.setattr(leads.runtime, "start", lambda *_, within, config, **__: begun.update(config=config) or leads.store._transaction(lambda conn: within(conn, "x")))
    with pytest.raises(RunBusyError):
        leads.launch(stale, stale["message"])
    with pytest.raises(ValueError, match="Another agent"):
        leads.store._transaction(lambda conn: leads.taken_up(run)(conn, "x"))


def test_a_stand_in_works_on_the_same_files(tmp_path, monkeypatch):
    leads, _, _, thread = offline(tmp_path, "hermes")
    seen = []
    monkeypatch.setattr(leads.runtime, "start", lambda *_, config, **__: seen.append(config))
    leads.launch(leads.thread(thread["id"]), "Do it")
    folder = seen[0]["worker_folder"]
    pathlib.Path(folder).mkdir(parents=True)
    leads.assign(leads.thread(thread["id"]), agentchoice.for_agent("horizon"), model={"provider": "ollama", "model": "test-model"})
    leads.launch(leads.thread(thread["id"]), "Do it")
    assert f"threads/{pathlib.Path(folder).name}" in seen[1]["thread_context"]


def test_a_stand_in_for_a_lead_does_not_start_the_same_thread_twice(tmp_path):
    leads, supervisor, lead, thread = offline(tmp_path)
    leads._write("UPDATE lead_threads SET told=1")
    ledger = leads.runtime.ledger
    first = ledger.start(lead, "hermes", "default", "chat", "Get it done", {"lead": True, "worker_seconds": 9})["id"]
    leads.runtime._event(first, "thread_started", {"thread_id": thread["id"], "number": 1, "conversation_id": thread["conversation_id"]})
    ledger.finish(first, "failed", error="Hermes reached a usage limit")
    leads.put_back(first)
    seen = []
    leads.turn = lambda lead, text, turn, **_: seen.append(turn.config)
    supervisor._tell(leads.lead(lead))
    assert "- started thread 1" in seen[0]["thread_context"]
    second = ledger.start(lead, "ollama", "test-model", "chat", "Again", seen[0])["id"]
    again = leads.call("start_thread", second, lead, {"title": thread["title"], "task": "Do it"})
    assert again["error"].startswith("You started thread 1 for this before")
    assert len(leads.threads(lead)) == 1
