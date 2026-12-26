"""The team chat: every working agent's status in one room, and the owner's messages to agents."""
import asyncio
import time

import pytest

from horizon import teamchat
from horizon.store import Store
from horizon.runtime import Runtime
from horizon.tools import Toolbox

from test_ade import ScriptedProvider, finish, text, use
from test_leads import (Team, _quick, eventually, ended, open_lead, said, serve, starter, tell,  # noqa: F401
                        threads, words)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(teamchat, "POLL_SECONDS", 0.05)


def room(client):
    response = client.get("/api/team-chat")
    assert response.status_code == 200, response.text
    return response.json()


def statuses(client, name=None):
    return [(item["status"], item["text"]) for item in room(client)["messages"]
            if item["kind"] == "status" and name in (None, item["sender_name"])]


def posted(client, status, name=None):
    return eventually(lambda: next((said for found, said in statuses(client, name) if found == status), None))


def write(client, words, to=None):
    response = client.post("/api/team-chat/messages", json={"text": words, "to": to})
    assert response.status_code == 200, response.text
    return response.json()["message"]


def chat(client, content, **payload):
    ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    return ident, tell(client, ident, content, **payload)


def worker(reply="All sorted."):
    """Looks at the files once, then answers."""
    def respond(_, messages, tools):
        start = max(index for index, item in enumerate(messages) if item["role"] == "user")
        return text(reply) if any(item["role"] == "tool" for item in messages[start:]) else use("list_files")
    return respond


def test_a_chat_joins_once_it_uses_tools(tmp_path):
    def respond(turn, messages, tools):
        return text("Four.") if "two and two" in said(messages) else worker()(turn, messages, tools)
    with serve(tmp_path, ScriptedProvider(respond)) as client:
        chat(client, "What is two and two?")
        ident, _ = chat(client, "Tidy: the notes @home")
        assert posted(client, "done") == "All sorted."
        agent, = room(client)["agents"]
        assert (agent["conversation_id"], agent["name"], agent["worker"]) == (ident, "Tidy the notes home", "Horizon")
        tell(client, ident, "And again")  # A second result is news of its own.
        eventually(lambda: sum(status == "done" for status, _ in statuses(client)) == 2)


def test_threads_and_their_lead_show_how_they_stand(tmp_path):
    answers = {"Do it": text("Which colour?\n\nQuestion for the user: Which colour?"), "Blue": text("It is blue now.")}
    with serve(tmp_path, Team(starter(), lambda message, *_: answers[message])) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert posted(client, "needs_you", "Do the work") == "Which colour?"
        thread = ended(client, lead, "needs_you")["conversation_id"]
        write(client, "Blue", thread)  # Answered right in the room.
        assert posted(client, "done", "Do the work") == "It is blue now."
        assert words(client, thread, "user") == ["Do it", "Blue"]
        assert not any("Blue" in item for item in words(client, lead, "user"))
        assert {item["kind"] for item in room(client)["agents"]} == {"thread", "lead"}


def test_two_agents_with_one_title_get_two_names(tmp_path):
    with serve(tmp_path, ScriptedProvider(worker())) as client:
        chat(client, "Tidy up")
        chat(client, "tidy up")
        eventually(lambda: sorted(item["name"].casefold() for item in room(client)["agents"]) == ["tidy up", "tidy up 2"])


def test_a_working_agent_reads_the_owner_before_its_next_step(tmp_path):
    seen = []

    def respond(turn, messages, tools):
        if turn == 1:
            return use("list_files")
        if turn == 2:
            # Looked up here, because the server's own look waits for this very reply.
            room_store.look(room_store._rows("SELECT conversation_id FROM runs")[0]["conversation_id"])
            agent, = room_store.agents()
            room_store.write("Keep the old file", agent["conversation_id"])
            room_store.write("Everybody: stop at five")
            return use("list_files", path=".")
        seen.append("\n".join(str(item.get("content")) for item in messages if item["role"] == "developer"))
        return text("Understood.")
    with serve(tmp_path, ScriptedProvider(respond)) as client:
        room_store = client.app.state.runtime.room
        ident, detail = chat(client, "Tidy up")
        assert detail["run"]["status"] == "completed"
        assert "Keep the old file" in seen[0] and "stop at five" in seen[0]
        time.sleep(0.3)
        assert words(client, ident, "user") == ["Tidy up"]  # Read once, so it is no turn of its own.


class Patient(ScriptedProvider):
    """Gives the server time between replies, as a real model does."""

    async def complete(self, messages, tools=None):
        await asyncio.sleep(0.15)
        return await super().complete(messages, tools)


def test_a_message_to_everyone_is_not_for_those_who_start_later(tmp_path):
    seen, statuses_seen = [], []

    def respond(turn, messages, tools):
        seen.append("\n".join(str(item.get("content")) for item in messages if item["role"] == "developer"))
        statuses_seen.extend(item["status"] for item in room_store.agents())
        return use("list_files", path=".") if turn in (1, 3, 4, 5) else text("Done.")
    with serve(tmp_path, Patient(respond)) as client:
        room_store = client.app.state.runtime.room
        ident, _ = chat(client, "Tidy up")
        posted(client, "done")
        room_store.store._transaction(lambda conn: room_store._insert(conn, "message", None, teamchat.OWNER, "Stop at five"))
        assert tell(client, ident, "Go on")["run"]["status"] == "completed"
        assert len(seen) == 6 and statuses_seen[-1] == "working"
        assert not any("Stop at five" in item for item in seen)


def test_a_message_to_a_finished_chat_is_its_next_turn(tmp_path):
    with serve(tmp_path, ScriptedProvider(worker())) as client:
        ident, _ = chat(client, "Tidy up", allow_web=False)
        posted(client, "done")
        write(client, "Sort them by date", ident)
        run = eventually(lambda: next((item for item in client.app.state.store.runs(ident)[1:]), None))
        assert finish(client, run["id"])["run"]["status"] == "completed"
        assert words(client, ident, "user") == ["Tidy up", "Sort them by date"]
        config = client.app.state.ledger.inputs(run["id"])["config"]
        assert config["allow_web"] is False and config["automatic"] is True


def test_the_answer_to_the_owner_shows_in_the_room(tmp_path):
    def respond(turn, messages, tools):
        if "What did you do?" in said(messages):
            return text("I tidied up.")
        if "Fail" in said(messages):
            raise ValueError("No such model")
        return worker()(turn, messages, tools)

    def answers():
        return [(item["sender_name"], item["text"]) for item in room(client)["messages"] if item["target_name"] == "You"]
    with serve(tmp_path, ScriptedProvider(respond)) as client:
        ident, _ = chat(client, "Tidy up")
        posted(client, "done")
        write(client, "What did you do?", ident)  # Answered without any tool, which is no work of its own.
        assert eventually(answers) == [("Tidy up", "I tidied up.")]
        write(client, "Sort them", ident)  # Answered after work: once as a message, not again as a status.
        eventually(lambda: len(answers()) == 2)
        write(client, "Fail", ident)
        assert "Did not answer" in posted(client, "failed")
        time.sleep(0.3)
        ends = [status for status, _ in statuses(client) if status != "working"]
        assert ends == ["done", "failed"]
        store = client.app.state.runtime.room
        assert {item["to"] for item in store.read(ident)["messages"] if "I tidied" in item["text"]} == {"the user"}


def test_a_status_leaves_out_tables_and_code():
    report = "## Phones\n\nI compared **two** phones.\n\n| Phone | Display |\n|---|---|\n| A | 6 in |\n\n```sh\nls\n```\nA is `smaller`."
    assert teamchat._brief(teamchat._gist(report)) == "I compared **two** phones. A is `smaller`."
    assert teamchat._gist("| A | B |") == "| A | B |"
    assert teamchat._gist("Look:\n```\nunfinished") == "Look:"


def test_a_lead_answers_the_owner_in_the_room(tmp_path):
    with serve(tmp_path, Team(starter(), lambda *_: text("Built."))) as client:
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
        posted(client, "done", next(item["name"] for item in room(client)["agents"] if item["kind"] == "lead"))
        before = len(client.app.state.store.runs(lead))
        write(client, "How is it going?", lead)
        eventually(lambda: any(item["target_name"] == "You" and item["sender"] == lead for item in room(client)["messages"]))
        assert len(client.app.state.store.runs(lead)) > before


def test_a_message_to_everyone_needs_someone_who_works(tmp_path):
    with serve(tmp_path, ScriptedProvider(worker())) as client:
        chat(client, "Tidy up")
        posted(client, "done")
        response = client.post("/api/team-chat/messages", json={"text": "Is anyone working?"})
        assert response.status_code == 409 and "Nobody is working right now" in response.text
        assert not any(item["kind"] == "message" for item in room(client)["messages"])


def test_a_message_that_cannot_be_delivered_says_why(tmp_path):
    with serve(tmp_path, ScriptedProvider(worker())) as client:
        ident, _ = chat(client, "Tidy up")
        posted(client, "done")
        client.app.state.store._transaction(lambda conn: conn.execute(
            "INSERT INTO archived_conversations VALUES (?)", (ident,)))
        write(client, "Sort them", ident)
        assert "archived" in posted(client, "refused")


def test_work_from_before_the_room_stays_out(tmp_path):
    store = Store(tmp_path / "old.sqlite")
    ident = store.create_conversation("Old work")["id"]
    runtime = Runtime(store, Toolbox(tmp_path / "files"), ScriptedProvider(None))
    run = runtime.ledger.start(ident, "ollama", "test-model", "chat", "Old", {})["id"]
    runtime.ledger.finish_step(runtime.ledger.begin_step(run, "tool", "list_files", None, {}), "succeeded", {})
    runtime.ledger.finish(run, "completed")
    time.sleep(0.01)
    late = teamchat.TeamChat(store, runtime)
    assert late.changed_since(late.since) == []


def test_the_page_refuses_what_makes_no_sense(tmp_path):
    with serve(tmp_path, ScriptedProvider(worker())) as client:
        for body in ({"text": ""}, {"text": "x" * 5_000}, {"text": "Hi", "who": "me"},
                     {"text": "Hi", "to": "00000000-0000-0000-0000-000000000000"}):
            assert client.post("/api/team-chat/messages", json=body).status_code in (400, 422), body
