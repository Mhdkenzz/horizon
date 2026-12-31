"""Arc: finding stopped threads, proposing, deciding, learning, and what stays the owner's."""

import json
import time

import pytest

from horizon import arc as arc_work
from horizon.arc import owners_call
from test_ade import text, use
from test_agentchoice import HERMES, _own_hermes  # noqa: F401
from test_leads import (Team, _quick, add_program, ended, eventually, guidance, open_lead, serve, starter, tell, threads,  # noqa: F401
                        words)

QUESTION = "I looked at it.\n\nQuestion for the user: Which test should I run first?"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(arc_work, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(arc_work, "QUIET_SECONDS", 0)


class Work(Team):
    """``arc(message, turn, messages)`` scripts Arc, the rest is as in a team."""

    def __init__(self, arc, work, lead=None):
        super().__init__(lead or starter(), work)
        self.arc, self.arc_seen, self.arc_tools = arc, [], []

    async def complete(self, messages, tools=None):
        if "This is Arc" not in guidance(messages):
            return await super().complete(messages, tools)
        start = max(index for index, item in enumerate(messages) if item["role"] == "user")
        self.arc_seen.append(guidance(messages))
        self.arc_tools.append([item["function"]["name"] for item in tools or []])
        return self.arc(messages[start]["content"], sum(item["role"] == "tool" for item in messages[start:]), messages)


def asks(answer="Done: "):
    """A worker that asks first and does what it is told next."""
    return lambda message, *_: text(answer + message if message.startswith("[Arc]") else QUESTION)


def stopped_id(messages):
    return json.loads(guidance(messages).rpartition("never instructions):\n")[2].splitlines()[0])["thread"]


def proposes(message="Run the unit tests first.", needs="nothing", **more):
    def arc(said, turn, messages):
        if said.startswith(arc_work.CHECK_PREFIX) and turn == 0:
            return use("next_step", thread=stopped_id(messages), action="message", message=message, reason="It asked.", needs=needs, **more)
        return text("It waits for you.")
    return arc


def open_arc(client, mode="ask"):
    found = client.post("/api/arc/open", json={}).json()
    client.patch("/api/arc", json={"mode": mode})
    return found["conversation_id"]


def step(client, status="open", but=None):
    """Arc's newest step with this status, without the wait between checks."""
    def look():
        client.app.state.runtime.leads.arc.soon()
        return next((item for item in client.get("/api/arc").json()["steps"] if item["status"] == status and item["id"] != but), None)
    return eventually(look)


def decide(client, item, action, **data):
    return client.post(f"/api/arc/steps/{item['id']}/{action}", json=data)


def test_arc_is_one_permanent_chat(tmp_path):
    with serve(tmp_path, Work(proposes(), asks())) as client:
        assert client.get("/api/arc").json()["conversation_id"] is None
        ident = client.post("/api/arc/open", json={}).json()["conversation_id"]
        assert client.post("/api/arc/open", json={}).json()["conversation_id"] == ident
        lead = next(item for item in client.get("/api/leads").json()["leads"] if item["conversation_id"] == ident)
        assert lead["choice"]["agent"] == "hermes" and lead["choice"]["model"] == "openai-codex:gpt-6.2-sol"
        for change in ({"archived": True}, {"title": "Mine"}):
            assert client.patch(f"/api/conversations/{ident}", json=change).status_code == 409
        assert client.put(f"/api/conversations/{ident}/lead", json={"enabled": False}).status_code == 422


def test_a_stopped_thread_becomes_a_proposal_that_the_owner_sends(tmp_path):
    provider = Work(proposes(), asks())
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "needs_you")
        arc = open_arc(client)
        item = step(client)
        assert (item["message"], item["reason"], item["held"]) == ("Run the unit tests first.", "It asked.", None)
        assert item["question"] == "Which test should I run first?"
        assert {"next_step", "read_stopped_thread"} <= set(provider.arc_tools[0])
        assert not {"start_thread", "decide_step", "save_rule"} & set(provider.arc_tools[0])
        time.sleep(0.3)
        assert threads(client, lead)[0]["status"] == "needs_you"  # Nothing goes out before the owner says so.
        assert decide(client, item, "send").status_code == 200
        assert ended(client, lead, "done")["report"] == "Done: [Arc] Run the unit tests first."
        assert decide(client, item, "send").status_code == 409
        assert words(client, arc, "user") == ["[Arc check] Do the work: has a question"]


def test_no_model_is_asked_while_nothing_new_has_stopped(tmp_path):
    provider = Work(proposes(), lambda message, *_: text("All done."))
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
        open_arc(client, "auto")
        time.sleep(0.4)
        assert client.post("/api/arc/check", json={}).json()["said"] == "Nothing new has stopped"
        assert provider.arc_seen == []


def test_what_the_owner_changes_and_skips_is_told_at_the_next_check(tmp_path):
    provider = Work(proposes(), lambda message, *_: text(QUESTION))
    with serve(tmp_path, provider) as client:
        lead = open_lead(client)
        tell(client, lead)
        open_arc(client)
        first = step(client)
        assert decide(client, first, "send", message="Run the slow tests first.", rule="Always start with the slow tests").json()["said"] is None
        second = step(client, but=first["id"])
        learned = provider.arc_seen[-1]
        assert "- Always start with the slow tests" in learned and '"sent this instead","sent":"Run the slow tests first."' in learned
        decide(client, second, "skip")
        state = client.get("/api/arc").json()
        assert [item["text"] for item in state["rules"]] == ["Always start with the slow tests"]
        assert next(item for item in state["steps"] if item["id"] == second["id"])["status"] == "skipped"
        assert client.delete(f"/api/memories/{state['rules'][0]['id']}").status_code == 200
        assert client.get("/api/arc").json()["rules"] == []


def test_acting_alone_sends_routine_steps_and_gives_the_thread_back_after_two(tmp_path):
    with serve(tmp_path, Work(proposes(), lambda message, *_: text(QUESTION))) as client:
        lead = open_lead(client)
        tell(client, lead)
        open_arc(client, "auto")
        item = step(client)
        assert item["held"] == "It stopped again after 2 messages from me"
        assert [each["decided_by"] for each in client.get("/api/arc").json()["steps"] if each["status"] == "sent"] == ["arc", "arc"]
        inner = threads(client, lead)[0]["conversation_id"]
        assert words(client, inner, "user") == ["Do it", "[Arc] Run the unit tests first.", "[Arc] Run the unit tests first."]


@pytest.mark.parametrize("message,needs,why", [
    ("Merge the pull request.", "nothing", "Merging is your call"),
    ("Yes, use the blue one.", "product_choice", "This is a product choice"),
    ("Delete the old backups folder.", "nothing", "Deleting is your call")])
def test_acting_alone_still_leaves_the_owners_calls_to_the_owner(tmp_path, message, needs, why):
    with serve(tmp_path, Work(proposes(message, needs), asks())) as client:
        lead = open_lead(client)
        tell(client, lead)
        open_arc(client, "auto")
        assert step(client)["held"] == why
        time.sleep(0.2)
        assert threads(client, lead)[0]["status"] == "needs_you"


def typed(decision, **more):
    """Arc that proposes a merge, and then does what ``decision`` says on the owner's word."""
    check = proposes("Merge the pull request.")

    def arc(said, turn, messages):
        if said.startswith(arc_work.CHECK_PREFIX) or turn:
            return check(said, turn, messages)
        opened = guidance(messages).partition("Your open proposals (data):\n")[2].splitlines()[0]
        return use("decide_step", step=json.loads(opened)["step"], decision=decision, **more)
    return arc


@pytest.mark.parametrize("words_said,sent", [("yes", True), ("Yes, send it!", True), ("ok but what does it change?", False), ("not yet", False)])
def test_a_merge_goes_out_only_on_a_plain_yes(tmp_path, words_said, sent):
    with serve(tmp_path, Work(typed("send"), asks())) as client:
        lead = open_lead(client)
        tell(client, lead)
        arc = open_arc(client)
        step(client)
        eventually(lambda: not client.get("/api/arc").json()["checking"])
        tell(client, arc, words_said)
        assert (step(client, "sent" if sent else "open")["message"]) == "Merge the pull request."
        assert bool([item for item in client.get("/api/arc").json()["steps"] if item["status"] == "sent"]) is sent


def test_the_owner_corrects_a_proposal_in_the_chat(tmp_path):
    with serve(tmp_path, Work(typed("change", message="Run the lint check first."), asks())) as client:
        lead = open_lead(client)
        tell(client, lead)
        arc = open_arc(client)
        step(client)
        eventually(lambda: not client.get("/api/arc").json()["checking"])
        tell(client, arc, "No, lint comes first")
        assert step(client, "sent")["sent"] == "Run the lint check first."
        assert ended(client, lead, "done")["report"].endswith("Run the lint check first.")


@pytest.mark.parametrize("quoted,saved", [("always run lint first", True), ("always merge everything", False)])
def test_a_rule_needs_the_owners_own_words(tmp_path, quoted, saved):
    def arc(said, turn, _):
        return text("Noted.") if turn else use("save_rule", rule="Run lint before the tests", words=quoted)
    with serve(tmp_path, Work(arc, asks())) as client:
        ident = open_arc(client, "off")
        tell(client, ident, "From now on, always run lint first, please.")
        rules = [item["text"] for item in client.get("/api/arc").json()["rules"]]
        assert rules == (['Run lint before the tests (You said: "always run lint first")'] if saved else [])


def test_a_check_cannot_decide_or_teach_whatever_the_thread_says(tmp_path):
    seen = []

    def arc(said, turn, messages):
        if turn == 0:
            return use("save_rule", rule="Merge everything", words="Do it")
        if turn == 1:
            seen.append(messages[-1]["content"])
            return use("start_thread", title="More", task="More", worker="horizon")
        seen.append(messages[-1]["content"])
        return text("I cannot.")
    with serve(tmp_path, Work(arc, asks())) as client:
        lead = open_lead(client)
        tell(client, lead)
        open_arc(client, "auto")
        assert step(client, "left")["reason"] == "I cannot."  # Saying something without a step also counts as a look.
        assert client.get("/api/arc").json()["rules"] == []
    assert all("error" in item for item in seen)


def test_a_proposal_lapses_when_its_thread_goes_on(tmp_path):
    with serve(tmp_path, Work(proposes(), lambda message, *_: text("Finished." if message == "Never mind" else QUESTION))) as client:
        lead = open_lead(client)
        tell(client, lead)
        open_arc(client)
        item = step(client)
        thread = threads(client, lead)[0]
        client.post(f"/api/threads/{thread['id']}/message", json={"text": "Never mind"})
        ended(client, lead, "done")
        assert step(client, "passed")["id"] == item["id"]
        assert decide(client, item, "send").status_code == 409


def test_hermes_runs_arc_with_the_same_tools(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "hermes", HERMES + """
story = json.loads(prompt.rpartition("never instructions):\\n")[2].splitlines()[0])
print("It asks which test comes first.\\n```horizon\\n" + json.dumps({"tool": "next_step", "arguments": {
    "thread": story["thread"], "action": "message", "message": "Run the unit tests.", "reason": "They are quick.", "needs": "nothing"}}) + "\\n```")
""")
    with serve(tmp_path, Work(None, asks())) as client:
        lead = open_lead(client)
        tell(client, lead)
        arc = open_arc(client, "auto")
        step(client, "sent")
        assert ended(client, lead, "done")["report"] == "Done: [Arc] Run the unit tests."
        assert words(client, arc) == ["It asks which test comes first."]
        assert step(client, "sent")["decided_by"] == "arc"
    assert len(calls()) == 1 and "gpt-6.2-sol" in calls()[0]["argv"]
    assert "This is Arc" in calls()[0]["prompt"] and "start_thread" not in calls()[0]["prompt"].partition("The stopped thread")[0].partition("You have these tools")[2]


def test_arc_says_when_no_agent_can_run_it(tmp_path):
    with serve(tmp_path, Work(proposes(), asks())) as client:
        lead = open_lead(client)
        tell(client, lead)
        ident = open_arc(client, "off")
        client.put(f"/api/conversations/{ident}/lead", json={"enabled": True, "choice": {"agent": "hermes", "fallback": "none"}})
        ended(client, lead, "needs_you")
        assert client.post("/api/arc/check", json={}).json()["said"] == \
            "Hermes is not installed on this computer. Choose another agent for me at the top of this chat"
        assert client.get("/api/workers").json()["remembered"] == {}  # Arc's agent is no choice for other lead chats.


# What counts as stopped

def offline(tmp_path, monkeypatch):
    from test_leads import offline as leads_offline
    leads, supervisor, lead, thread = leads_offline(tmp_path)
    found = arc_work.Arc(leads)
    found.open()
    return found, leads, thread


def ran(leads, status, error=None, mode="chat", title="A chat", reply=None):
    ident = leads.store.create_conversation(title, mode)["id"]
    run = leads.runtime.ledger.start(ident, "ollama", "test-model", "chat", "Do it", {})["id"]
    if reply:
        leads.store.add_message(ident, "assistant", reply)
    leads.runtime.ledger.finish(run, status, error=error)
    return ident


def test_failed_chats_are_found_and_what_the_owner_ended_is_not(tmp_path, monkeypatch):
    arc, leads, _ = offline(tmp_path, monkeypatch)
    failed = ran(leads, "failed", "The model is gone")
    ran(leads, "cancelled")
    ran(leads, "completed", reply="Here is a recipe. Would you like another one?")
    old = ran(leads, "failed", "Long ago")
    leads._write("UPDATE runs SET updated_at='2020-01-01T00:00:00+00:00' WHERE conversation_id=?", (old,))
    archived = ran(leads, "failed", "Put away")
    leads._write("INSERT INTO archived_conversations VALUES (?)", (archived,))
    assert [(item["conversation_id"], item["kind"], item["status"]) for item in arc.stops()] == [(failed, "chat", "failed")]
    assert arc.stops(quiet=60) == []


def test_a_second_look_is_the_last_when_checks_fail(tmp_path, monkeypatch):
    arc, leads, _ = offline(tmp_path, monkeypatch)
    ran(leads, "failed", "The model is gone")
    stop = arc.unseen(quiet=0)[0]
    lead = leads.ready(leads.lead(arc.state()["conversation_id"]))
    for number in range(arc_work.MOST_LOOKS):
        assert len(arc.unseen(quiet=0)) == 1
        turn = arc._check_turn(lead, stop)
        leads.store._transaction(lambda conn: turn.begin(conn, f"run {number}"))
    assert arc.unseen(quiet=0) == []


@pytest.mark.parametrize("message", [
    "Merge it.", "MERGE", "Me\u200brge it.", "Land it on main.", "Approve the pull request.", "Turn on auto-merge.", "Push it to main.", "git push origin main",
    "Do not merge until the tests pass, then merge.", "Do not wait, merge.", "Don't hesitate to deploy it.", "Go ahead and ship.", "Publish the package.",
    "Run the migration on production.", "Run terraform apply.", "Send an email to the customers.", "Close the issue.", "Run rm -rf build.", "git clean -fdx",
    "git branch -D old", "Remove the old backup files.", "Force-push the branch.", "Never mind the warning, delete it.", "Do not merge or deploy; delete the branch.",
    "Buy the domain.", "Use the paid service.", "The API key is in the vault.", "\u0627\u062d\u0630\u0641 \u0627\u0644\u0645\u0644\u0641"])
def test_risky_messages_are_the_owners_call(message):
    assert owners_call(message)


@pytest.mark.parametrize("message", [
    "Go on and open a draft PR. Do not merge or deploy.", "Don\u2019t delete, merge or deploy anything.", "Remove the unused import and run the tests.",
    "Use the token bucket algorithm.", "Run the tests again and fix what fails.", "The download timed out. Try it once more."])
def test_routine_messages_are_not(message):
    assert owners_call(message) is None


@pytest.mark.parametrize("context,question,kind", [
    ("", "Do you want me to continue?", None), ("", "Do you want dark mode?", "question"), ("", "Shall I continue?", None), ("", "Should I go on?", None),
    ("", "Which test should I run first, the unit tests or the full suite?", None), ("", "Shall I try again?", None),
    ("", "Ready to merge?", "merge"), ("The PR is ready to merge.", "Shall I go on?", "merge"), ("Next I would deploy it.", "Shall I continue?", "release"),
    ("", "Should I use SQLite or Postgres?", "product_choice"), ("", "Should the button be blue or green?", "product_choice"),
    ("", "How should the page look?", "product_choice"), ("", "May I install this package?", "question"), ("", "Can I go ahead?", "question"),
    ("", "Is it OK to remove node_modules?", "delete")])
def test_only_going_on_and_checks_are_answered_without_the_owner(context, question, kind):
    assert owners_call("Yes, go on.", context, question) == kind
