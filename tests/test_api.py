import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from horizon.api import _memory_timestamp, _stream_run_events, create_app
from horizon.ledger import Ledger
from horizon.providers import ProviderError
from horizon.runtime import RunBusyError
from horizon.store import Store


class FakeRegistry:
    def get_profile(self, provider_id=None):
        return {"id": provider_id or "openai", "model": "fake-model", "configured": True}

    async def discover_models(self, provider_id):
        return ["fake-model"]


class FakeRuntime:
    def __init__(self, store):
        self.store = store
        self.tasks = {}

    async def start(self, conversation_id, content, model=None, mode="chat", provider_id=None):
        self.store.add_message(conversation_id, "user", content)
        run = self.store.create_run(conversation_id, model or "fake-model", mode)
        self.store.add_event(run["id"], "token", {"text": "response"})
        self.store.add_event(run["id"], "done", {})
        if content != "pending":
            run = self.store.update_run(run["id"], "completed")
        return run

    def cancel(self, run_id):
        return bool(self.store.update_run(run_id, "cancelled"))


def setup_client(tmp_path):
    database = tmp_path / "api.sqlite3"
    runtime = FakeRuntime(Store(database))
    app = create_app(database, tmp_path / "workspace", registry=FakeRegistry(), runtime=runtime)
    client = TestClient(app, base_url="http://127.0.0.1:8787")
    return client, app


def test_config_and_conversation_round_trip(tmp_path):
    client, _ = setup_client(tmp_path)
    config = client.get("/api/config").json()
    assert [p["id"] for p in config["providers"]] == ["ollama", "openai"]
    assert config["providers"][0]["default_model"] == "fake-model"
    assert config["providers"][0]["models"] == ["fake-model"]
    assert config["default_provider"] == "openai"
    created = client.post("/api/conversations", json={"title": "Hello", "mode": "chat"})
    assert created.status_code == 200
    conversation = created.json()["conversation"]
    detail = client.get(f"/api/conversations/{conversation['id']}").json()
    assert detail["conversation"]["title"] == "Hello"
    assert detail["messages"] == [] and detail["runs"] == []
    assert client.get("/api/conversations/not-an-id").status_code == 400
    assert client.post("/api/conversations", json={"mode": "unknown"}).status_code == 422
    assert client.post("/api/conversations", json={"mode": []}).status_code == 422
    room = client.post("/api/conversations", json={"mode": "room"}).json()["conversation"]
    assert room["mode"] == "agent_room"


def test_saved_agent_membership_and_empty_thread_reuse(tmp_path):
    client, app = setup_client(tmp_path)
    assert client.put("/api/agents/alpha", json={"instructions": "Alpha"}).status_code == 200
    assert client.put("/api/agents/beta", json={"instructions": "Beta"}).status_code == 200
    direct = client.post("/api/conversations", json={"agents": ["alpha"]}).json()["conversation"]
    group = client.post("/api/conversations", json={"agents": ["alpha", "beta"]}).json()["conversation"]
    assert direct["mode"] == "chat" and direct["agents"] == ["alpha"]
    assert group["mode"] == "agent_room" and group["agents"] == ["alpha", "beta"]
    assert client.get("/api/conversations").json()["conversations"][0]["agents"] == ["alpha", "beta"]
    assert client.get(f"/api/conversations/{group['id']}").json()["conversation"]["agents"] == ["alpha", "beta"]
    assert client.put("/api/selection", json={"conversation_id": group["id"]}).json()["conversation"]["agents"] == ["alpha", "beta"]
    assert client.get("/api/selection").json()["conversation"]["agents"] == ["alpha", "beta"]

    reused = client.post("/api/conversations", json={"agents": ["alpha", "beta"], "reuse_empty": True})
    assert reused.json()["conversation"]["id"] == group["id"]
    assert client.post("/api/conversations", json={"agents": ["missing"]}).status_code == 422
    assert client.post("/api/conversations", json={"reuse_empty": "yes"}).status_code == 422

    app.state.store.add_message(group["id"], "user", "occupied")
    fresh = client.post("/api/conversations", json={"agents": ["alpha", "beta"], "reuse_empty": True})
    assert fresh.json()["conversation"]["id"] != group["id"]
    assert client.delete("/api/agents/alpha").status_code == 200
    assert client.get(f"/api/conversations/{direct['id']}").json()["conversation"]["agents"] == ["alpha"]


def test_agent_monitor_settings_survive_older_profile_updates(tmp_path):
    client, _ = setup_client(tmp_path)
    created = client.put("/api/agents/triager", json={
        "instructions": "Initial", "sources": ["github"], "scan_interval_minutes": 15})
    assert created.status_code == 200
    omitted = client.put("/api/agents/triager", json={"instructions": "Edited"})
    assert omitted.status_code == 200
    assert omitted.json()["config"]["sources"] == ["github"]
    assert omitted.json()["config"]["scan_interval_minutes"] == 15

    interval_only = client.put("/api/agents/triager", json={"scan_interval_minutes": 30})
    assert interval_only.status_code == 200, interval_only.text
    assert interval_only.json()["config"]["sources"] == ["github"]
    assert interval_only.json()["config"]["scan_interval_minutes"] == 30

    paused = client.put("/api/agents/triager", json={"sources": [], "scan_interval_minutes": 0})
    assert paused.status_code == 200, paused.text
    assert paused.json()["config"]["sources"] == []
    assert paused.json()["config"]["scan_interval_minutes"] == 0


def test_run_and_sse_replay_with_last_event_id(tmp_path):
    client, _ = setup_client(tmp_path)
    conversation = client.post("/api/conversations", json={}).json()["conversation"]
    response = client.post(f"/api/conversations/{conversation['id']}/runs", json={"content": "hello", "provider": "ollama", "model": "fake-model"})
    assert response.status_code == 200
    run = response.json()["run"]
    events = client.get(f"/api/runs/{run['id']}/events")
    lines = events.text.splitlines()
    assert "event: message" in lines
    payloads = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    ids = [int(line[4:]) for line in lines if line.startswith("id: ")]
    assert [item["kind"] for item in payloads] == ["token", "done"]
    assert ids[0] < ids[1]
    replay = client.get(f"/api/runs/{run['id']}/events", headers={"Last-Event-ID": str(ids[0])})
    assert len([line for line in replay.text.splitlines() if line.startswith("data: ")]) == 1
    detail = client.get(f"/api/conversations/{conversation['id']}").json()
    assert detail["messages"][0]["content"] == "hello"


def test_database_busy_run_is_reported_as_conflict(tmp_path):
    class Registry(FakeRegistry):
        provider_id = "ollama"
        model = "fake-model"

    app = create_app(tmp_path / "busy.sqlite", tmp_path / "workspace", registry=Registry())
    conversation = app.state.store.create_conversation()["id"]
    app.state.ledger.start(conversation, "ollama", "fake-model", "chat", "first", {})
    with pytest.raises(RunBusyError):
        app.state.ledger.start(conversation, "ollama", "fake-model", "chat", "second", {})
    client = TestClient(app, base_url="http://127.0.0.1:8787")
    response = client.post(f"/api/conversations/{conversation}/runs", json={
        "content": "second", "provider": "ollama", "model": "fake-model"})
    assert response.status_code == 409


def test_deep_json_and_lone_surrogate_bodies_are_rejected(tmp_path):
    client, app = setup_client(tmp_path)
    conversation_url = "/api/conversations"
    nested = b'{"nested":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}"
    too_deep = client.post(conversation_url, content=nested,
                           headers={"content-type": "application/json"})
    surrogate = client.post(conversation_url, content=b'{"title":"' + b"\\ud800" + b'"}',
                            headers={"content-type": "application/json"})
    assert too_deep.status_code == 422
    assert surrogate.status_code == 422
    assert app.state.store.list_conversations() == []


def test_run_detail_exposes_its_own_final_assistant_result(tmp_path):
    client, app = setup_client(tmp_path)
    store, ledger = app.state.store, app.state.ledger
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "fake-model", "chat", "review", {})
    store.add_event(run["id"], "message", {
        "role": "assistant", "content": "A finding remains; the text mentions GOAL_REVIEW_CLEAR."})
    store.add_message(conversation, "assistant", "GOAL_REVIEW_CLEAR")

    result = client.get(f"/api/runs/{run['id']}").json()
    assert result["final_result"] == {
        "role": "assistant",
        "content": "A finding remains; the text mentions GOAL_REVIEW_CLEAR.",
        "has_tool_calls": False,
    }


def test_conversation_history_pages_preserve_order_and_tool_calls(tmp_path):
    client, app = setup_client(tmp_path)
    store = app.state.store
    thread = store.create_conversation()["id"]
    other = store.create_conversation()["id"]
    history = [store.add_message(thread, role, text) for role, text in (
        ("user", "First"),
        ("assistant", "Second"),
        ("assistant_tool_call", "Read file"),
        ("tool", "File contents"),
        ("assistant", "Last"),
    )]
    foreign = store.add_message(other, "user", "Other conversation")
    with store._connection() as conn:
        conn.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z'")
    first_run = store.create_run(thread, "first")
    latest = store.create_run(thread, "second")
    with store._connection() as conn:
        conn.execute("UPDATE runs SET created_at='2026-01-01T00:00:00.000Z'")
        conn.execute("UPDATE runs SET id=? WHERE id=?", ("ffffffff-ffff-ffff-ffff-ffffffffffff", first_run["id"]))
        conn.execute("UPDATE runs SET id=? WHERE id=?", ("00000000-0000-0000-0000-000000000001", latest["id"]))
    path = f"/api/conversations/{thread}"

    head = client.get(path, params={"message_limit": 2}).json()
    assert [row["id"] for row in head["messages"]] == [row["id"] for row in history[2:]]
    assert [run["model"] for run in head["runs"]] == ["second"]
    assert head["history"] == {"has_more": True, "before": history[2]["id"], "event_cursor": 0}
    older = client.get(path, params={"message_limit": 2, "before_message": head["history"]["before"]}).json()
    assert [row["id"] for row in older["messages"]] == [row["id"] for row in history[:2]]
    assert older["history"] == {"has_more": False, "before": None, "event_cursor": 0}
    assert client.get(path, params={"message_limit": 2, "before_message": foreign["id"]}).status_code == 404
    assert len(client.get(path).json()["runs"]) == 2
    assert len(client.get(path).json()["messages"]) == 5
    assert client.put("/api/selection", json={"conversation_id": thread}).status_code == 200
    startup = client.get("/api/workspace/startup", params={"message_limit": 2}).json()
    assert {conversation["id"] for conversation in startup["conversations"]} == {thread, other}
    assert startup["selected"] == head


def test_active_history_and_event_cursor_share_a_snapshot(tmp_path, monkeypatch):
    client, app = setup_client(tmp_path)
    store = app.state.store
    ledger = app.state.ledger
    with store._connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    thread = store.create_conversation()["id"]
    run = ledger.start(thread, "ollama", "fake-model", "chat", "hello", {})
    start_cursor = store.events(run["id"])[0]["id"]
    read_page = store.message_page

    def finish_between_reads(connection, conversation_id, limit, before):
        page = read_page(connection, conversation_id, limit, before)
        answer = store.add_message(thread, "assistant", "finished")
        store.add_event(run["id"], "message", answer)
        ledger.finish(run["id"], "completed")
        return page

    path = f"/api/conversations/{thread}?message_limit=60"
    with monkeypatch.context() as patch:
        patch.setattr(store, "message_page", finish_between_reads)
        active = client.get(path).json()
    assert [message["content"] for message in active["messages"]] == ["hello"]
    assert active["runs"][0]["status"] == "running"
    assert active["history"]["event_cursor"] == start_cursor
    replay = client.get(f"/api/runs/{run['id']}/events", params={"after": start_cursor}).text
    assert '"kind": "message"' in replay and '"kind": "run_completed"' in replay
    terminal = client.get(path).json()
    assert [message["content"] for message in terminal["messages"]] == ["hello", "finished"]
    assert terminal["runs"][0]["status"] == "completed"


def test_startup_interruption_is_replayable_after_last_event_id(tmp_path):
    client, app = setup_client(tmp_path)
    store = app.state.store
    conversation = store.create_conversation()
    run = store.create_run(conversation["id"], "fake-model")
    previous = store.add_event(run["id"], "run_started", {"status": "running"})

    with client:
        response = client.get(f"/api/runs/{run['id']}/events", headers={"Last-Event-ID": str(previous["id"])})

    payloads = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert len(payloads) == 1
    assert payloads[0]["kind"] == "run_failed"
    assert payloads[0]["data"] == {"status": "interrupted", "error": "Process restarted"}


async def test_sse_drains_terminal_events_appended_between_yields(tmp_path):
    store = Store(tmp_path / "stream.sqlite3")
    conversation = store.create_conversation()
    run = store.create_run(conversation["id"], "fake-model")
    initial = store.add_event(run["id"], "token", {"text": "partial"})
    request = Request({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "GET", "scheme": "http", "path": "/events",
        "raw_path": b"/events", "query_string": b"", "headers": [],
        "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8787),
    })
    stream = _stream_run_events(store, request, run["id"], 0)

    first = await anext(stream)
    assert first.startswith(f"id: {initial['id']}\n")
    store.update_run(run["id"], "completed")
    terminal = store.add_event(run["id"], "run_completed", {"status": "completed"})
    second = await anext(stream)
    assert second.startswith(f"id: {terminal['id']}\n")
    assert '"kind": "run_completed"' in second
    try:
        await anext(stream)
    except StopAsyncIteration:
        pass
    else:
        raise AssertionError("terminal stream should close after draining appended events")


async def test_sse_wakes_all_subscribers_on_committed_run_events(tmp_path):
    store = Store(tmp_path / "live.sqlite3")
    ledger = Ledger(store)
    conversation = store.create_conversation()
    run = ledger.start(conversation["id"], "ollama", "fake-model", "chat", "hello", {})
    cursor = store.events(run["id"])[0]["id"]

    class Connection:
        def __init__(self):
            self.waiting = asyncio.Event()

        async def is_disconnected(self):
            self.waiting.set()
            return False

    connections = [Connection(), Connection()]
    streams = [_stream_run_events(store, connection, run["id"], cursor) for connection in connections]
    receivers = [asyncio.create_task(anext(stream)) for stream in streams]
    await asyncio.gather(*(connection.waiting.wait() for connection in connections))
    await asyncio.to_thread(ledger.finish, run["id"], "cancelled")
    replies = await asyncio.gather(*receivers)
    assert all('"kind": "run_cancelled"' in reply for reply in replies)
    await asyncio.gather(*(stream.aclose() for stream in streams))
    assert not store._run_waiters


def test_cancel_memory_and_workspace_files(tmp_path):
    client, _ = setup_client(tmp_path)
    conv = client.post("/api/conversations", json={}).json()["conversation"]
    run = client.post(f"/api/conversations/{conv['id']}/runs", json={"content": "pending"}).json()["run"]
    assert client.post(f"/api/runs/{run['id']}/cancel").json() == {"cancelled": True}

    memory = client.post("/api/memories", json={"content": "A useful fact", "scope": "project"}).json()["memory"]
    assert client.get("/api/memories").json()["memories"][0]["id"] == memory["id"]
    assert client.patch(f"/api/memories/{memory['id']}", json={"content": "Updated fact"}).json()["memory"]["content"] == "Updated fact"
    assert client.delete(f"/api/memories/{memory['id']}").json() == {"deleted": True}
    assert client.delete(f"/api/memories/{memory['id']}").status_code == 404

    (tmp_path / "workspace" / "note.txt").write_text("note", encoding="utf-8")
    files = client.get("/api/files").json()["files"]
    assert files[0]["path"] == "note.txt"
    assert client.get("/api/files/content", params={"path": "note.txt"}).json()["content"] == "note"
    assert client.get("/api/files/content", params={"path": "../secret"}).status_code == 400


def test_typed_memory_api_replacement_and_repo_fact_freshness(tmp_path):
    client, app = setup_client(tmp_path)
    repo_path = tmp_path / "source"
    repo_path.mkdir()
    subprocess.run(["git", "init", "-q", str(repo_path)], check=True)
    subprocess.run(["git", "-C", str(repo_path), "config", "user.name", "Horizon Test"], check=True)
    subprocess.run(["git", "-C", str(repo_path), "config", "user.email", "test@localhost"], check=True)
    (repo_path / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_path), "commit", "-qm", "initial"], check=True)
    repository = app.state.workspaces.register(repo_path)
    head = subprocess.check_output(["git", "-C", str(repo_path), "rev-parse", "HEAD"], text=True).strip()

    legacy = client.post("/api/memories", json={"content": "Old client memory"}).json()["memory"]
    assert legacy["kind"] == "note" and legacy["key"] is None
    assert client.post("/api/memories", json={"content": "No key", "kind": "preference"}).status_code == 422
    assert client.post("/api/memories", json={"content": "Bad key", "key": 3}).status_code == 422
    assert client.post("/api/memories", json={"content": "Overflow", "kind": "fact", "key": "overflow",
                                               "checked_at": "9999-12-31T23:59:59Z"}).status_code == 422

    (repo_path / "README.md").write_text("dirty\n", encoding="utf-8")
    dirty_fact = client.post("/api/memories", json={"content": "Dirty source", "kind": "fact", "key": "dirty",
                                                    "scope": "project", "repository_id": repository["id"]})
    assert dirty_fact.status_code == 422 and "Commit source repository" in dirty_fact.json()["detail"]
    (repo_path / "README.md").write_text("initial\n", encoding="utf-8")

    saved = client.post("/api/memories", json={
        "content": "The route is stable", "kind": "fact", "key": "route",
        "scope": "project", "repository_id": repository["id"],
    })
    assert saved.status_code == 200, saved.text
    fact = saved.json()["memory"]
    assert fact["checked_at"].endswith("Z") and fact["repo_revision"] == head
    fact_edit = client.patch(f"/api/memories/{fact['id']}", json={"content": "Changed without checking"})
    assert fact_edit.status_code == 200
    fact_edit = fact_edit.json()["memory"]
    assert fact_edit["id"] != fact["id"] and fact_edit["checked_at"] is None
    stale_edit = next(item for item in client.get("/api/memories", params={"q": "Changed"}).json()["memories"]
                      if item["id"] == fact_edit["id"])
    assert stale_edit["stale"] and stale_edit["stale_reason"] == "unknown_timestamp"
    checked = datetime.fromisoformat(fact["checked_at"].replace("Z", "+00:00"))
    expires = datetime.fromisoformat(fact["expires_at"].replace("Z", "+00:00"))
    assert timedelta(minutes=59) < expires - checked <= timedelta(hours=1)
    custom_expiry = client.post("/api/memories", json={
        "content": "A manually timed fact", "kind": "fact", "key": "manual-expiry", "scope": "user",
        "checked_at": "2029-12-31T23:00:00Z", "expires_at": "2030-01-01T00:00:00Z",
    })
    assert custom_expiry.json()["memory"]["expires_at"] == "2030-01-01T00:00:00.000Z"

    preference = client.post("/api/memories", json={
        "content": "Use the new route", "kind": "preference", "key": "route",
        "scope": "project", "repository_id": repository["id"],
        "supersedes_id": fact_edit["id"],
    })
    assert preference.status_code == 200
    # A non-fact is not allowed to replace a fact with different metadata.
    updated = client.patch(f"/api/memories/{fact['id']}", json={"content": "The route moved"})
    assert updated.status_code == 422

    edited = client.patch(f"/api/memories/{preference.json()['memory']['id']}",
                          json={"content": "Use the stable route"})
    assert edited.status_code == 200
    successor = edited.json()["memory"]
    assert successor["id"] != preference.json()["memory"]["id"]
    history = client.get("/api/memories").json()["memories"]
    by_id = {item["id"]: item for item in history}
    assert by_id[fact["id"]]["superseded"] is True
    assert by_id[preference.json()["memory"]["id"]]["superseded_by"] == successor["id"]
    scoped_history = client.get("/api/memories", params={"repository_id": repository["id"]}).json()["memories"]
    assert all(item["scope"] == "user" or item.get("repository_id") == repository["id"] for item in scoped_history)
    assert len(client.get("/api/memories", params={"limit": 1}).json()["memories"]) == 1

    (repo_path / "README.md").write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_path), "commit", "-qm", "change"], check=True)
    fact_rows = client.get("/api/memories", params={"q": "route", "repository_id": repository["id"]}).json()["memories"]
    stale_fact = next(item for item in fact_rows if item["id"] == fact["id"])
    assert stale_fact["stale"] is True and stale_fact["stale_reason"] == "dependency_changed"


def test_write_endpoints_require_loopback_host_and_origin(tmp_path):
    client, _ = setup_client(tmp_path)
    assert client.post("/api/conversations", json={}, headers={"Host": "attacker.example"}).status_code in {400, 403}
    assert client.post("/api/conversations", json={}, headers={"Origin": "https://attacker.example"}).status_code == 403
    assert client.post("/api/conversations", json={}, headers={"Origin": "http://localhost:8787"}).status_code == 403
    assert client.get("/api/conversations", headers={"Host": "attacker.example"}).status_code == 400


def test_json_content_type_is_required(tmp_path):
    client, _ = setup_client(tmp_path)
    assert client.post("/api/conversations", content="{}", headers={"Content-Type": "text/plain"}).status_code == 415


def test_request_validation_and_payload_limit(tmp_path):
    client, _ = setup_client(tmp_path)
    assert client.post("/api/memories", json={"content": "x", "scope": "private"}).status_code == 422
    assert client.post("/api/memories", json={"content": "x", "kind": []}).status_code == 422
    assert client.post("/api/memories", content=b"x" * 1_000_001, headers={"Content-Type": "application/json"}).status_code == 413
    assert client.post("/api/conversations", content=b"NaN", headers={"Content-Type": "application/json"}).status_code == 400


def test_git_timeouts_are_handled_by_memory_endpoints(tmp_path, monkeypatch):
    client, app = setup_client(tmp_path)
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.name", "Horizon Test"], check=True)
    subprocess.run(["git", "-C", str(repository), "config", "user.email", "test@localhost"], check=True)
    (repository / "README.md").write_text("ready\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repository), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "initial"], check=True)
    registered = client.post("/api/repositories", json={"path": str(repository)}).json()["repository"]
    checked = datetime.now(timezone.utc)
    app.state.store.add_memory("Known repository fact", scope="project", repository_id=registered["id"],
                               kind="fact", key="fact", checked_at=checked.isoformat(),
                               expires_at=(checked + timedelta(days=1)).isoformat(), repo_revision="old")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(["git"], 20)

    monkeypatch.setattr("horizon.api.git", timeout)
    listed = client.get("/api/memories", params={"repository_id": registered["id"]})
    assert listed.status_code == 200
    assert listed.json()["memories"][0]["stale_reason"] == "dependency_unavailable"
    saved = client.post("/api/memories", json={"content": "New fact", "kind": "fact", "key": "new",
                                               "scope": "project", "repository_id": registered["id"]})
    assert saved.status_code == 422 and "Could not resolve repository HEAD" in saved.json()["detail"]


def test_start_run_maps_only_busy_runtime_errors_to_conflict(tmp_path):
    client, app = setup_client(tmp_path)
    conversation = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    runtime = app.state.runtime
    for error, expected in ((ProviderError("provider unavailable"), 503),
                            (RuntimeError("unexpected runtime failure"), 503),
                            (RunBusyError("A run is already active for this conversation"), 409)):
        async def fail(*args, _error=error, **kwargs):
            raise _error
        runtime.start = fail
        response = client.post(f"/api/conversations/{conversation}/runs", json={"content": "hello"})
        assert response.status_code == expected


def test_missing_run_resume_is_not_found(tmp_path):
    client, _ = setup_client(tmp_path)
    missing = "00000000-0000-0000-0000-000000000001"
    assert client.post(f"/api/runs/{missing}/resume").status_code == 404


def test_memory_timestamp_timezone_overflow_is_validation_error():
    with pytest.raises(HTTPException) as error:
        _memory_timestamp("0001-01-01T00:00:00+23:59", "checked_at")
    assert error.value.status_code == 422


def test_cleanup_rejects_non_finite_days(tmp_path, monkeypatch):
    async def infinite_body(request):
        return {"days": float("inf")}

    monkeypatch.setattr("horizon.api._body", infinite_body)
    client, _ = setup_client(tmp_path)
    response = client.post("/api/coding/cleanup", content="{}", headers={"Content-Type": "application/json"})
    assert response.status_code == 422


def test_codex_closes_when_runtime_shutdown_fails(tmp_path):
    runtime = FakeRuntime(Store(tmp_path / "shutdown.sqlite"))

    async def fail_close():
        raise RuntimeError("runtime close failed")

    runtime.close = fail_close

    class Codex:
        closed = False

        async def close(self):
            self.closed = True

    registry = FakeRegistry()
    registry.codex = Codex()
    app = create_app(tmp_path / "shutdown.sqlite", tmp_path / "workspace", registry=registry, runtime=runtime)
    with pytest.raises(RuntimeError, match="runtime close failed"):
        with TestClient(app, base_url="http://127.0.0.1"):
            pass
    assert registry.codex.closed


def test_expected_predecessor_requires_idempotency_request_id(tmp_path):
    client, _ = setup_client(tmp_path)
    conversation = client.post("/api/conversations", json={}).json()["conversation"]
    response = client.post(f"/api/conversations/{conversation['id']}/runs", json={
        "content": "Continue", "expected_run_id": "00000000-0000-0000-0000-000000000001",
    })
    assert response.status_code == 422
    assert "request_id" in response.json()["detail"]


def test_api_needs_no_login_and_denies_framing(tmp_path):
    client = TestClient(create_app(tmp_path / "horizon.sqlite", tmp_path / "workspace"), base_url="http://127.0.0.1")
    response = client.get("/api/config")
    assert response.status_code == 200
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    for path in ("/login", "/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    assert client.get("/api/config", headers={"Host": "evil.example"}).status_code == 400


def test_invalid_monitor_profiles_are_rejected_and_isolated_when_stored(tmp_path):
    client, app = setup_client(tmp_path)
    invalid = client.put("/api/agents/new-bad-monitor", json={
        "sources": ["calendar"], "scan_interval_minutes": 15})
    assert invalid.status_code == 422

    app.state.store._transaction(lambda conn: conn.executemany(
        "INSERT INTO agent_profiles(name,config) VALUES (?,?)",
        [("bad-monitor", json.dumps({"sources": ["calendar"], "scan_interval_minutes": 15})),
         ("broken-json", "{")]))
    response = client.get("/api/agents")
    assert response.status_code == 200
    agents = {agent["name"]: agent for agent in response.json()["agents"]}
    assert agents["bad-monitor"]["monitor"]["status"] == "error"
    assert "Invalid stored monitor configuration" in agents["bad-monitor"]["monitor"]["error"]
    assert agents["broken-json"]["config"] == {}
    assert agents["broken-json"]["monitor"]["status"] == "error"


def test_agent_optional_instructions_provider_and_model_can_be_cleared(tmp_path):
    client, _ = setup_client(tmp_path)
    saved = client.put("/api/agents/editor", json={
        "instructions": "Review carefully", "provider": "openai", "model": "cloud-model"})
    assert saved.status_code == 200
    cleared = client.put("/api/agents/editor", json={
        "instructions": None, "provider": None, "model": None})
    assert cleared.status_code == 200, cleared.text
    assert not {"instructions", "provider", "model"}.intersection(cleared.json()["config"])


def test_coding_run_preflight_rejects_invalid_inputs_before_task_creation(tmp_path):
    client, _ = setup_client(tmp_path)
    conversation = client.post("/api/conversations", json={"mode": "coding"}).json()["conversation"]
    response = client.post(f"/api/conversations/{conversation['id']}/runs/validate", json={
        "content": "Make a code change", "mode": "coding", "verification": {"invalid": True}})
    assert response.status_code == 422
    assert client.get("/api/coding/tasks").json()["tasks"] == []


def test_malformed_deep_or_lone_surrogate_json_is_a_client_error(tmp_path):
    client, _ = setup_client(tmp_path)
    nested = b'{"value":' + b"[" * 10000 + b"0" + b"]" * 10000 + b"}"
    deep = client.post("/api/conversations", content=nested, headers={"Content-Type": "application/json"})
    surrogate = client.post("/api/conversations", content=b'{"title":"\\ud800"}',
                            headers={"Content-Type": "application/json"})
    assert deep.status_code == 422
    assert surrogate.status_code == 422 and "lone surrogates" in surrogate.json()["detail"]
