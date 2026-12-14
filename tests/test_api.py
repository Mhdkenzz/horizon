import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from starlette.requests import Request

from horizon.api import _stream_run_events, create_app
from horizon.ledger import Ledger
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


def test_api_authentication_login_cookie_and_frame_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_API_TOKEN", "fixture-token")
    client, _ = setup_client(tmp_path)
    shell = client.get("/")
    assert shell.status_code == 200
    assert shell.headers["x-frame-options"] == "DENY"
    client.headers.pop("Authorization")
    assert client.get("/api/config").status_code == 401
    assert client.get("/api/config", headers={"Authorization": "Bearer wrong"}).status_code == 401
    authorized = client.get("/api/config", headers={"Authorization": "Bearer fixture-token"})
    assert authorized.status_code == 200
    assert authorized.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in authorized.headers["content-security-policy"]
    login = client.post("/auth/login", json={"token": "fixture-token"},
                        headers={"Origin": "http://127.0.0.1:8787"})
    assert login.status_code == 204
    assert login.content == b""
    assert "httponly" in login.headers["set-cookie"].lower()
    cookie = login.headers["set-cookie"].lower()
    assert "samesite=strict" in cookie
    assert "path=/api" in cookie
    assert "max-age=" not in cookie and "expires=" not in cookie
    assert "fixture-token" not in login.headers["set-cookie"]
    session = client.cookies.get("horizon_session")
    assert session != "fixture-token"
    assert client.get("/api/config").status_code == 200
    rejected = client.get("/api/config", headers={"Host": "attacker.example"})
    assert rejected.status_code == 400
    assert rejected.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in rejected.headers["content-security-policy"]


def test_api_rejects_invalid_browser_login(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_API_TOKEN", "fixture-token")
    client, _ = setup_client(tmp_path)
    client.headers.pop("Authorization")
    assert client.post("/auth/login", json={"token": "wrong"},
                       headers={"Origin": "http://127.0.0.1:8787"}).status_code == 401
    assert client.get("/api/config").status_code == 401


def test_browser_login_rejects_cross_origin_request(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_API_TOKEN", "fixture-token")
    client, _ = setup_client(tmp_path)
    client.headers.pop("Authorization")
    response = client.post("/auth/login", json={"token": "fixture-token"},
                           headers={"Origin": "https://attacker.example"})
    assert response.status_code == 403
    assert "horizon_session" not in client.cookies


def test_api_default_token_is_private_file_and_login_page_is_public(tmp_path, monkeypatch):
    monkeypatch.delenv("HORIZON_API_TOKEN", raising=False)
    monkeypatch.setattr("horizon.api.state_root", lambda: tmp_path / "state")
    client, _ = setup_client(tmp_path)
    client.headers.pop("Authorization")
    assert client.get("/login").status_code == 200
    token_file = tmp_path / "state" / "api-token"
    assert token_file.stat().st_mode & 0o777 == 0o600
    token = token_file.read_text().strip()
    assert token
    assert client.post("/auth/login", json={"token": token},
                       headers={"Origin": "http://127.0.0.1:8787"}).status_code == 204
    assert client.get("/api/config").status_code == 200


def test_browser_session_rejects_unknown_cookie(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_API_TOKEN", "fixture-token")
    client, _ = setup_client(tmp_path)
    client.headers.pop("Authorization")
    client.cookies.set("horizon_session", "not-a-session", path="/api")
    assert client.get("/api/config").status_code == 401


def test_token_file_symlink_is_rejected_without_reading_target(tmp_path, monkeypatch):
    import pytest
    from horizon.api import _api_token

    monkeypatch.delenv("HORIZON_API_TOKEN", raising=False)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.write_text("do-not-read")
    (state / "api-token").symlink_to(outside)
    with pytest.raises((OSError, RuntimeError)):
        _api_token(state)


def test_token_file_with_permissive_mode_is_rejected(tmp_path, monkeypatch):
    import pytest
    from horizon.api import _api_token

    monkeypatch.delenv("HORIZON_API_TOKEN", raising=False)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    token_file = state / "api-token"
    token_file.write_text("existing-token")
    token_file.chmod(0o644)
    with pytest.raises(RuntimeError, match="permissions"):
        _api_token(state)


def test_browser_session_validates_even_with_invalid_bearer_header(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_API_TOKEN", "fixture-token")
    client, _ = setup_client(tmp_path)
    client.headers.pop("Authorization")
    login = client.post("/auth/login", json={"token": "fixture-token"},
                        headers={"Origin": "http://127.0.0.1:8787"})
    assert login.status_code == 204
    response = client.get("/api/config", headers={"Authorization": "Bearer stale"})
    assert response.status_code == 200


def test_cli_token_command_reports_unsafe_token_path(tmp_path, monkeypatch, capsys):
    from horizon.cli import main

    monkeypatch.delenv("HORIZON_API_TOKEN", raising=False)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    (state / "api-token").symlink_to(tmp_path / "outside")
    monkeypatch.setattr("horizon.api.state_root", lambda: state)
    assert main(["auth-token"]) == 2
    assert "Traceback" not in capsys.readouterr().err


def test_cli_token_action_retrieves_local_owner_token(tmp_path, monkeypatch, capsys):
    from horizon.cli import main

    monkeypatch.delenv("HORIZON_API_TOKEN", raising=False)
    state = tmp_path / "state"
    monkeypatch.setattr("horizon.api.state_root", lambda: state)
    state.mkdir()
    token_file = state / "api-token"
    token_file.write_text("fixture-token\n")
    token_file.chmod(0o600)
    assert main(["auth-token"]) == 0
    assert capsys.readouterr().out.strip() == token_file.read_text().strip()


def test_cli_token_action_uses_configured_environment_token(monkeypatch, capsys):
    from horizon.cli import main

    monkeypatch.setenv("HORIZON_API_TOKEN", "configured-fixture")
    assert main(["auth-token"]) == 0
    assert capsys.readouterr().out.strip() == "configured-fixture"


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


def test_expected_predecessor_requires_idempotency_request_id(tmp_path):
    client, _ = setup_client(tmp_path)
    conversation = client.post("/api/conversations", json={}).json()["conversation"]
    response = client.post(f"/api/conversations/{conversation['id']}/runs", json={
        "content": "Continue", "expected_run_id": "00000000-0000-0000-0000-000000000001",
    })
    assert response.status_code == 422
    assert "request_id" in response.json()["detail"]


def test_logout_invalidates_session_and_clears_cookie(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_API_TOKEN", "fixture-token")
    client, _ = setup_client(tmp_path)
    client.headers.pop("Authorization")
    origin = {"Origin": "http://127.0.0.1:8787"}
    assert client.post("/auth/login", json={"token": "fixture-token"}, headers=origin).status_code == 204
    session = client.cookies.get("horizon_session")
    assert client.get("/api/config").status_code == 200
    out = client.post("/api/auth/logout", headers=origin)
    assert out.status_code == 204
    assert "horizon_session" in out.headers["set-cookie"] and "max-age=0" in out.headers["set-cookie"].lower()
    client.cookies.set("horizon_session", session, path="/api")
    assert client.get("/api/config").status_code == 401
    assert client.post("/api/auth/logout", headers=origin).status_code == 401


def test_docs_and_openapi_are_disabled_and_data_routes_need_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_API_TOKEN", "fixture-token")
    client, app = setup_client(tmp_path)
    client.headers.pop("Authorization")
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code in {404, 401}
        assert "openapi" not in client.get(path).text.lower()
    public = {"/login", "/auth/login"}
    for route in app.routes:
        path = getattr(route, "path", "")
        if path and not path.startswith("/api/") and path != "/" and path not in public:
            raise AssertionError(f"unexpected unauthenticated route {path}")
    for route in app.routes:
        path = getattr(route, "path", "")
        if path.startswith("/api/") and "{" not in path and "GET" in getattr(route, "methods", ()):
            assert client.get(path).status_code == 401, path


def test_cli_client_token_sources(tmp_path, monkeypatch):
    from horizon.cli import Client

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    token_file = state / "api-token"
    token_file.write_text("file-token\n")
    token_file.chmod(0o600)
    monkeypatch.setattr("horizon.api.state_root", lambda: state)
    monkeypatch.setenv("HORIZON_API_TOKEN", "env-token")
    assert Client("http://127.0.0.1:8787").http.headers["Authorization"] == "Bearer env-token"
    monkeypatch.delenv("HORIZON_API_TOKEN")
    assert Client("http://127.0.0.1:8787").http.headers["Authorization"] == "Bearer file-token"
    token_file.unlink()
    assert "Authorization" not in Client("http://127.0.0.1:8787").http.headers


def test_cli_reports_missing_token_on_401(tmp_path, monkeypatch, capsys):
    import httpx
    from horizon.cli import main

    monkeypatch.delenv("HORIZON_API_TOKEN", raising=False)
    monkeypatch.setattr("horizon.api.state_root", lambda: tmp_path / "empty")
    real = httpx.Client

    def fake(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda r: httpx.Response(401, json={"detail": "Authentication required"}))
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake)
    code = main(["send", "hello"])
    assert code == 2
    assert "no API token found" in capsys.readouterr().err
