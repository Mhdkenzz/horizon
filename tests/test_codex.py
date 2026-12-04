import json
import sys
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.providers import ProviderError, ProviderRegistry


@pytest.fixture
def codex_registry(tmp_path):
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
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialized":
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
        result = {"thread": {"id": "thread"}}
    elif method == "turn/start":
        text = params["input"][0]["text"]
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
        event = {"threadId": "thread", "turnId": "turn"}
        emit({"method": "item/completed", "params": {**event, "item": {"type": "agentMessage", "text": answer}}})
        emit({"method": "thread/tokenUsage/updated", "params": {**event, "tokenUsage": {
            "total": {"inputTokens": 12, "outputTokens": 4, "totalTokens": 16}
        }}})
        emit({"method": "turn/completed", "params": {**event, "turn": {"id": "turn", "status": "completed"}}})
        result = {"turn": {"id": "turn"}}
    emit({"id": message["id"], "result": result})
""")
    binary.chmod(0o700)
    registry = ProviderRegistry({"HORIZON_CODEX_BIN": str(binary), "OPENAI_API_KEY": "test-key",
                                 "CODEX_API_KEY": "test-key", "HORIZON_GMAIL_REFRESH_TOKEN": "test-gmail",
                                 "HORIZON_GITHUB_NOTIFICATIONS_TOKEN": "test-github"})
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


async def test_codex_rejects_api_key_auth_and_accepts_official_login(codex_registry, monkeypatch):
    codex = codex_registry.codex

    class ApiKeyServer:
        async def request(self, method, params):
            assert method == "account/read"
            return {"account": {"type": "apiKey"}}

    @asynccontextmanager
    async def api_key_server():
        yield ApiKeyServer(), ""

    with monkeypatch.context() as patch:
        patch.setattr(codex, "app_server", api_key_server)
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
