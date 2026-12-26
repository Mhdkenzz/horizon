"""Reused database connections, and answers to what the page asks again and again."""
import json
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from horizon.api import _stream_run_events, create_app
from horizon.goals import Goals
from horizon.store import MAX_IDLE_CONNECTIONS, Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.sqlite3")


def test_an_operation_takes_the_connection_of_an_earlier_one(store):
    with store._connection() as first:
        with store._connection() as inside:
            assert inside is not first
    with store._connection() as later:
        assert later in (first, inside)


def test_a_half_read_result_does_not_hold_on_to_old_data(store):
    for title in ("One", "Two", "Three"):
        store.create_conversation(title)
    with store._connection() as conn:
        rows = conn.execute("SELECT title FROM conversations")
        rows.fetchone()
    store.create_conversation("Four")
    with store._connection() as again:
        assert again is conn
        assert again.execute("SELECT count(*) FROM conversations").fetchone()[0] == 4
    with pytest.raises(sqlite3.ProgrammingError):
        rows.fetchone()


def test_an_open_transaction_ends_with_its_operation(store):
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM conversations")
    assert not conn.in_transaction
    assert store.create_conversation("Kept") == store.list_conversations()[0]


def test_a_connection_that_failed_is_not_used_again(store):
    with pytest.raises(sqlite3.OperationalError):
        with store._connection() as conn:
            conn.execute("SELECT * FROM no_such_table")
    with store._connection() as other:
        assert other is not conn
    with pytest.raises(ZeroDivisionError):
        store._transaction(lambda c: (c.execute("INSERT INTO conversations VALUES ('x','x','chat','x','x')"), 1 / 0))
    assert store.list_conversations() == []


def test_closing_lets_go_of_every_connection_and_the_store_still_works(store):
    ident = store.create_conversation("Kept")["id"]
    with store._connection() as busy:
        store.close()
        assert busy.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        busy.execute("SELECT 1")
    assert store.get_conversation(ident)["title"] == "Kept"
    assert not store._idle.waiting


def test_only_a_few_connections_wait(store):
    ready = threading.Barrier(MAX_IDLE_CONNECTIONS + 4)

    def work():
        with store._connection():
            ready.wait(10)
    threads = [threading.Thread(target=work) for _ in range(MAX_IDLE_CONNECTIONS + 4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(store._idle.waiting) == MAX_IDLE_CONNECTIONS


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "h.sqlite3", tmp_path / "work"), base_url="http://127.0.0.1") as client:
        yield client


@pytest.mark.parametrize("path", ["/api/conversations", "/api/goals?all=true", "/api/leads", "/api/team-chat"])
def test_the_page_gets_nothing_while_nothing_changed(client, path):
    first = client.get(path)
    assert first.status_code == 200 and first.headers["etag"]
    same = client.get(path, headers={"If-None-Match": first.headers["etag"]})
    assert (same.status_code, same.content) == (304, b"") and same.headers["x-frame-options"] == "DENY"
    assert client.get(path, headers={"If-None-Match": '"other"'}).json() == first.json()


def test_a_change_reaches_the_page(client):
    tag = client.get("/api/conversations").headers["etag"]
    made = client.post("/api/conversations", json={"title": "Zoë"}).json()["conversation"]
    answer = client.get("/api/conversations", headers={"If-None-Match": tag})
    assert answer.status_code == 200 and answer.json()["conversations"] == [{**made, "archived": False}]


def test_lists_name_the_agents_of_each_conversation_and_leave_out_the_archived(client):
    for name in ("ada", "bert"):
        assert client.put(f"/api/agents/{name}", json={"instructions": "Help"}).status_code == 200
    room = client.post("/api/conversations", json={"title": "Room", "agents": ["bert", "ada"]}).json()["conversation"]
    gone = client.post("/api/conversations", json={"title": "Gone"}).json()["conversation"]
    client.patch(f"/api/conversations/{gone['id']}", json={"archived": True})
    shown = client.get("/api/conversations").json()["conversations"]
    assert [(item["title"], item["agents"]) for item in shown] == [("Room", ["bert", "ada"])]
    assert client.get("/api/workspace/startup").json()["conversations"] == [room]
    everything = client.get("/api/conversations?include_archived=true").json()["conversations"]
    assert {item["title"]: item["archived"] for item in everything} == {"Room": False, "Gone": True}


def test_goals_are_listed_as_they_are_described(client):
    store, goals = client.app.state.store, client.app.state.runtime.goals
    for text in ("First", "Second"):
        goal = goals.create(text, "ollama", "m")
        store._transaction(lambda conn, ident=goal["id"]: conn.executemany(
            "INSERT INTO goal_steps(id,goal_id,kind,text,status) VALUES (?,?,'work',?,'pending')",
            [(f"{ident}-{number}", ident, f"Step {number}") for number in (2, 1)]))
    board = goals.board()
    assert board == [goals.describe(goal) for goal in goals.list()]
    assert [step["text"] for step in board[0]["steps"]][-2:] == ["Step 2", "Step 1"]


async def test_events_that_wait_are_sent_together(store):
    class Connected:
        async def is_disconnected(self):
            return False

    run = store.create_run(store.create_conversation("Chat")["id"], "m")["id"]
    ids = [store.add_event(run, "note", {"text": f"line {number}\nnext"})["id"] for number in range(3)]
    stream = _stream_run_events(store, Connected(), run, ids[0])
    first = await anext(stream)
    frames = [json.loads(frame.split("data: ", 1)[1]) for frame in first.strip().split("\n\n")]
    assert [frame["id"] for frame in frames] == ids[1:] and frames[0]["data"] == {"text": "line 1\nnext"}
    last = store.add_event(run, "note", {})["id"]
    store.update_run(run, "completed")
    assert [f"id: {last}\n" in part for part in [part async for part in stream]] == [True]


def test_a_goal_made_in_the_same_millisecond_as_the_run_before_it_counts_as_later(store):
    goals = Goals(store)
    conversation = store.create_conversation()["id"]
    run = store.create_run(conversation, "m")
    goal = goals.create("Do it", "ollama", "m", conversation_id=conversation)
    store._transaction(lambda conn: conn.execute("UPDATE goals SET created_at=? WHERE id=?", (run["created_at"], goal["id"])))
    goals.update(goal["id"], status="stopped", decided=True)
    assert goals.was_stopped(run, None)


def test_memories_saved_in_the_same_millisecond_keep_their_order(store):
    saved = [store.add_memory(f"The user has cat number {n}", scope="user")["id"] for n in range(12)]
    store._transaction(lambda conn: conn.execute("UPDATE memories SET created_at='2026-01-01T00:00:00.000Z'"))
    assert [item["id"] for item in store.list_memories()] == saved
