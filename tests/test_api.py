import json
from fastapi.testclient import TestClient
from starlette.requests import Request

from horizon.api import _stream_run_events, create_app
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
    assert client.post("/api/memories", content=b"x" * 1_000_001, headers={"Content-Type": "application/json"}).status_code == 413
