import asyncio
import io
import json

from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.cli import dispatch, parser
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox
from test_session_context import SessionProvider, _run_session, _tool_reply


def test_owner_documents_are_editable_bounded_and_frozen_on_next_conversation(tmp_path):
    db = tmp_path / "owner" / "db.sqlite3"
    workspace = tmp_path / "workspace"
    app = create_app(db, workspace)
    store = app.state.store
    conversation = store.create_conversation()["id"]
    (workspace / "USER.md").write_text("workspace counterfeit")

    with TestClient(app, base_url="http://localhost") as client:
        for name in ("MEMORY.md", "USER.md"):
            url = f"/api/memory/documents/{name}"
            assert client.get(url).json() == {"name": name, "content": "", "max_chars": 2000}
            assert client.put(url, json={"content": "external edit"}, headers={"Origin": "https://example.com"}).status_code == 403
            assert client.put(url, json={"content": "x" * 2001}).status_code == 422
            assert client.put(url, json={"content": f"initial {name}\n"}).status_code == 200
            assert client.get(url).json()["content"] == f"initial {name}\n"
            assert (db.parent / name).read_text() == f"initial {name}\n"
        assert client.put("/api/memory/documents/SOUL.md", json={"content": "not editable here"}).status_code == 404
        first = _run_session(store, workspace, conversation)[0][0]
        assert "initial USER.md" in first and "initial MEMORY.md" in first and "counterfeit" not in first
        assert client.put("/api/memory/documents/USER.md", json={"content": "new owner text\n"}).status_code == 200
        assert client.put("/api/memory/documents/MEMORY.md", json={"content": ""}).status_code == 200
        assert client.get("/api/memory/documents/USER.md").json()["content"] == "new owner text\n"
        assert client.get("/api/memory/documents/MEMORY.md").json()["content"] == ""

    store = Store(db)
    assert "initial USER.md" in _run_session(store, workspace, conversation)[0][0]
    fresh = _run_session(store, workspace, store.create_conversation()["id"])[0][0]
    assert "new owner text" in fresh and "initial" not in fresh and "counterfeit" not in fresh


def test_owner_memory_cli_edit_and_show(tmp_path, monkeypatch):
    db = tmp_path / "owner" / "db.sqlite3"
    app = create_app(db, tmp_path / "workspace")

    class Client:
        def call(self, method, path, payload=None, **query):
            result = http.request(method, f"/api/{path}", json=payload, params=query)
            assert result.status_code == 200, result.text
            return result.json()

    with TestClient(app, base_url="http://localhost") as http:
        monkeypatch.setattr("sys.stdin", io.StringIO("- Prefer focused diffs.\n"))
        cli = parser()
        assert dispatch(Client(), cli.parse_args(["memory", "edit", "MEMORY.md", "-"]))["name"] == "MEMORY.md"
        assert dispatch(Client(), cli.parse_args(["memory", "show", "MEMORY.md"]))["content"] == "- Prefer focused diffs.\n"


def test_legacy_rows_not_retrieved_written_or_extracted_with_auto_memory_off(tmp_path, monkeypatch):
    # Automatic memory (tests/test_memory_design.py) is opt-out; with it off nothing is recalled or saved.
    store = Store(tmp_path / "state" / "db.sqlite3")
    for editor in ("emacs", "vim"):
        store.add_memory(editor, scope="user", key="editor", kind="preference")
    store.add_memory("LEGACY_AUTO_EDITOR", scope="user", source="auto")
    saved = store.list_memories()
    seen = []

    def respond(turn, messages):
        seen.extend(messages)
        if turn == 1:
            return {"role": "assistant", "tool_calls": [{"function": {"name": "remember_memory",
                "arguments": json.dumps({"content": "Remember my editor", "scope": "user"})}}]}
        assert "error" in _tool_reply(messages)
        return {"role": "assistant", "content": "Done."}

    provider = SessionProvider(respond)

    async def run():
        runtime = Runtime(store, Toolbox(tmp_path / "workspace"), provider, auto_memory=False, post_task_check=False)
        run_id = runtime.start(store.create_conversation()["id"], "What editor should I use?")["id"]
        await runtime.tasks[run_id]
        await runtime.close()
        assert store.get_run(run_id)["status"] == "completed"
        assert not store.events(run_id, kind="memory_retrieved")

    asyncio.run(run())
    assert len(provider.requests) == 2
    assert "remember_memory" not in provider.requests[0][1]
    assert all(editor not in str(seen) for editor in ("emacs", "vim", "LEGACY_AUTO_EDITOR"))
    assert store.list_memories() == saved

    with TestClient(create_app(store.path, tmp_path / "workspace"), base_url="http://localhost") as client:
        assert client.get("/api/memories", params={"q": "emacs"}).json()["memories"][0]["content"] == "emacs"
        assert client.post("/api/memories", json={"content": "new"}).status_code == 410
        assert client.patch(f"/api/memories/{saved[0]['id']}", json={"content": "changed"}).status_code == 410
        assert client.delete(f"/api/memories/{saved[0]['id']}").status_code == 410
        assert store.list_memories() == saved

def test_retired_memory_artifact_is_owner_readable_but_not_model_readable(tmp_path):
    from horizon.ledger import Ledger

    store = Store(tmp_path / "state" / "db.sqlite3")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "test", "test", "chat", "seed", {})["id"]
    step = ledger.begin_step(run, "tool", "remember_memory", None, {})
    saved = {"note": "archival content"}
    ledger.finish_step(step, "succeeded", {"artifact": True}, artifact=saved)
    assert ledger.artifact(run, step) == saved
    assert ledger.artifact(run, step, for_model=True) is None