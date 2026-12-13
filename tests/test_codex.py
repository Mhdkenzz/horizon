import json
import os
import sys
import tempfile
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.providers import ProviderError, ProviderRegistry


@pytest.fixture
def codex_registry(tmp_path):
    return _codex_registry(tmp_path)


def _codex_registry(tmp_path, **extra):
    """A local protocol peer with the same stdio framing as the Codex CLI."""
    binary = tmp_path / "codex"
    binary.write_text(f"#!{sys.executable}\n" + """
import json
import os
import sys

def emit(message):
    print(json.dumps(message), flush=True)

assert "OPENAI_API_KEY" not in os.environ
assert "CODEX_API_KEY" not in os.environ
assert not any(name.startswith(("HORIZON_GMAIL_", "HORIZON_GITHUB_")) for name in os.environ)
log = open(os.environ["CODEX_TEST_LOG"], "a")
threads = {}
waiting = {}
turns = 0

def finish(event, answer):
    emit({"method": "item/completed", "params": {**event, "item": {"type": "agentMessage", "text": answer}}})
    emit({"method": "thread/tokenUsage/updated", "params": {**event, "tokenUsage": {
        "total": {"inputTokens": 12, "outputTokens": 4, "totalTokens": 16}
    }}})
    emit({"method": "turn/completed", "params": {**event, "turn": {"id": event["turnId"], "status": "completed"}}})

for line in sys.stdin:
    message = json.loads(line)
    log.write(json.dumps({"pid": os.getpid(), **message}) + "\\n")
    log.flush()
    method = message.get("method")
    if method == "initialized":
        continue
    if method is None:
        # Horizon's answer to a native tool call: report what it returned, then end the turn.
        event = waiting.pop(message["id"])
        text = message["result"]["contentItems"][0]["text"]
        finish(event, "Workspace receipt received" if "sample" in text else "Tool output missing")
        continue
    params = message["params"]
    result = {}
    if method == "account/read":
        result = {"account": {"type": "chatgpt", "email": "private@example.invalid"}}
    elif method == "model/list":
        result = {"data": [
            {"model": "gpt-test", "displayName": "GPT Test", "isDefault": True},
            {"model": "hidden-model", "hidden": True}
        ]}
    elif method == "account/rateLimits/read":
        result = {"rateLimits": {"primary": {"usedPercent": 20, "windowDurationMins": 300}}}
    elif method == "account/login/start":
        result = {"authUrl": "https://auth.openai.com/example", "loginId": "login"}
        emit({"method": "account/login/completed", "params": {"loginId": "login", "success": True}})
    elif method == "thread/start":
        assert params["model"] == "gpt-test"
        assert params["ephemeral"] and params["environments"] == [] and params["approvalPolicy"] == "never"
        if os.environ.get("CODEX_TEST_NO_DYNAMIC") and "dynamicTools" in params:
            emit({"id": message["id"], "error": {"code": -32600, "message": "unknown field dynamicTools"}})
            continue
        thread = f"thread-{len(threads)}"
        threads[thread] = params
        result = {"thread": {"id": thread}}
    elif method == "turn/start":
        turns += 1
        text = params["input"][-1]["text"]
        event = {"threadId": params["threadId"], "turnId": f"turn-{turns}"}
        result = {"turn": {"id": event["turnId"]}}
        emit({"id": message["id"], "result": result})
        native = "dynamicTools" in threads[params["threadId"]]
        if native and "tool probe" in text:
            waiting[1000 + turns] = event
            emit({"id": 1000 + turns, "method": "item/tool/call", "params": {
                **event, "callId": "call-1", "namespace": None, "tool": "read_file",
                "arguments": {"path": "example.txt"}}})
            continue
        answer = "Ready"
        if "outputSchema" in params:
            if "tool probe" in text and "tool_call_id" not in text:
                reply = {"content": "", "tool_calls": [
                    {"name": "read_file", "arguments": json.dumps({"path": "example.txt"})}
                ]}
            else:
                reply = {"content": "Workspace receipt received" if "tool_call_id" in text else "Ready",
                         "tool_calls": []}
            answer = json.dumps(reply)
        finish(event, answer)
        continue
    emit({"id": message["id"], "result": result})
""")
    binary.chmod(0o700)
    registry = ProviderRegistry({"HORIZON_CODEX_BIN": str(binary), "OPENAI_API_KEY": "test-key",
                                 "CODEX_TEST_LOG": str(tmp_path / "codex.log"), "PATH": os.environ.get("PATH", ""),
                                 "CODEX_API_KEY": "test-key", "HORIZON_GMAIL_REFRESH_TOKEN": "test-gmail",
                                 "HORIZON_GITHUB_NOTIFICATIONS_TOKEN": "test-github", **extra})
    return registry


def test_codex_chat_uses_saved_thread_model_and_horizon_tools(tmp_path, codex_registry):
    workspace = tmp_path / "workspace"
    app = create_app(tmp_path / "horizon.sqlite", workspace, registry=codex_registry)
    (workspace / "example.txt").write_text("sample")
    with TestClient(app, base_url="http://localhost") as client:
        config = client.get("/api/config").json()
        assert "private@example.invalid" not in json.dumps(config)
        codex = next(provider for provider in config["providers"] if provider["id"] == "codex")
        assert codex["configured"] and codex["models"] == ["gpt-test"]
        assert codex["usage"][0]["used_percent"] == 20

        first, second = [client.post("/api/conversations", json={}).json()["conversation"]["id"] for _ in range(2)]
        first_path, second_path = f"/api/conversations/{first}", f"/api/conversations/{second}"
        cloud_choice = {"provider": "codex", "model": "gpt-test"}
        local_choice = {"provider": "ollama", "model": "qwen:local"}
        assert client.put(f"{first_path}/model", json=cloud_choice).json() == cloud_choice
        assert client.put(f"{second_path}/model", json=local_choice).json() == local_choice
        response = client.post(f"{first_path}/runs", json={"content": "tool probe"})
        assert response.status_code == 200, response.text
        run_id = response.json()["run"]["id"]
        client.get(f"/api/runs/{run_id}/events").raise_for_status()
        run = client.get(f"/api/runs/{run_id}").json()
        assert run["run"]["status"] == "completed"
        assert run["inputs"]["provider"] == "codex"
        assert any(s["name"] == "read_file" and s["status"] == "succeeded" for s in run["steps"])
        assert any(s["result"].get("usage", {}).get("total_tokens") == 16 for s in run["steps"])
        first_thread = client.get(first_path).json()
        assert first_thread["messages"][-1]["content"] == "Workspace receipt received"
        assert first_thread["model_selection"] == cloud_choice
        assert client.get(second_path).json()["model_selection"] == local_choice
        follow_up = client.post(f"{first_path}/runs", json={"content": "thanks"}).json()["run"]["id"]
        client.get(f"/api/runs/{follow_up}/events").raise_for_status()
        assert client.get(f"/api/runs/{follow_up}").json()["run"]["status"] == "completed"

    log = [json.loads(line) for line in (tmp_path / "codex.log").read_text().splitlines()]
    starts = [item for item in log if item.get("method") == "thread/start"]
    native = [item for item in starts if "dynamicTools" in item["params"]]
    assert len(native) == 1
    turns = [item for item in log if item.get("method") == "turn/start"
             and item["params"]["threadId"] == f"thread-{starts.index(native[0])}"]
    # One kept-open server carries every model turn, and one Codex thread with native tools carries
    # both runs of the conversation: each turn sends only what is new instead of replaying it.
    assert len({item["pid"] for item in starts}) == 1
    assert len(native) == 1 and native[0]["params"]["developerInstructions"].startswith("You are Horizon")
    assert "read_file" in [tool["name"] for tool in native[0]["params"]["dynamicTools"]]
    assert [turn["params"]["input"][-1]["text"] for turn in turns] == ["tool probe", "thanks"]
    assert "outputSchema" not in turns[0]["params"]
    answer = next(item for item in log if "result" in item and "contentItems" in item["result"])
    assert "sample" in answer["result"]["contentItems"][0]["text"] and answer["result"]["success"]


@pytest.mark.parametrize("setting", [{"HORIZON_CODEX_NATIVE_TOOLS": "0"}, {"CODEX_TEST_NO_DYNAMIC": "1"}])
def test_codex_falls_back_to_json_tool_replies(tmp_path, setting):
    registry = _codex_registry(tmp_path, **setting)
    workspace = tmp_path / "workspace"
    app = create_app(tmp_path / "horizon.sqlite", workspace, registry=registry)
    (workspace / "example.txt").write_text("sample")
    with TestClient(app, base_url="http://localhost") as client:
        client.get("/api/config")
        conversation = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        client.put(f"/api/conversations/{conversation}/model", json={"provider": "codex", "model": "gpt-test"})
        run_id = client.post(f"/api/conversations/{conversation}/runs", json={"content": "tool probe"}).json()["run"]["id"]
        client.get(f"/api/runs/{run_id}/events").raise_for_status()
        run = client.get(f"/api/runs/{run_id}").json()
        assert run["run"]["status"] == "completed"
        assert any(s["name"] == "read_file" and s["status"] == "succeeded" for s in run["steps"])
        assert client.get(f"/api/conversations/{conversation}").json()["messages"][-1]["content"] == (
            "Workspace receipt received")
    assert registry.codex._native is False


def test_context_update_sends_only_the_changed_tail():
    from horizon.codex import _context_update, _matches

    before = "Rules\nStay in the workspace.\nReceipts: []"
    assert _context_update(before, before) == ""
    update = _context_update(before, "Rules\nStay in the workspace.\nReceipts: [read_file]")
    assert update.endswith("\nReceipts: [read_file]") and "Stay in" not in update
    call = {"function": {"name": "read_file", "arguments": "{}"}}
    assert _matches(("calls", [("read_file", "{}")]), {"role": "assistant", "content": "", "tool_calls": [call]})
    assert not _matches(("calls", [("read_file", "{}")]), {"role": "assistant", "content": "Done"})
    assert _matches(("text", "Done here"), {"role": "assistant", "content": "Done"})


async def test_codex_rejects_api_key_auth_and_accepts_official_login(codex_registry, monkeypatch):
    codex = codex_registry.codex

    class ApiKeyServer:
        closed = False

        async def request(self, method, params):
            assert method == "account/read"
            return {"account": {"type": "apiKey"}}

        async def close(self):
            self.closed = True

    @asynccontextmanager
    async def api_key_server():
        yield ApiKeyServer(), ""

    async def api_key_spawn():
        return ApiKeyServer(), tempfile.TemporaryDirectory()

    with monkeypatch.context() as patch:
        patch.setattr(codex, "_spawn", api_key_spawn)
        with pytest.raises(ProviderError, match="Connect your ChatGPT account"):
            await codex_registry.resolve("codex").complete([{"role": "user", "content": "Hi"}])

    assert await codex.start_login() == "https://auth.openai.com/example"
    await codex._login
    assert codex.login_status() == {"pending": False, "succeeded": True, "error": None}
    assert (await codex.describe())["connection"] == "connected"

    @asynccontextmanager
    async def slow_app_server():
        raise TimeoutError
        yield

    with monkeypatch.context() as patch:
        patch.setattr(codex, "app_server", slow_app_server)
        profile = await codex.describe(refresh=True)
        assert profile["configured"]
        assert "latest Codex check did not finish" in profile["detail"]

    monkeypatch.setattr(codex, "app_server", api_key_server)
    assert (await codex.describe(refresh=True))["connection"] == "sign_in"
