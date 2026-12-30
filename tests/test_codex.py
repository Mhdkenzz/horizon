import asyncio
import json
import os
import sys
import tempfile
from contextlib import asynccontextmanager
from types import SimpleNamespace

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

spent = {}

def finish(event, answer):
    emit({"method": "item/completed", "params": {**event, "item": {"type": "agentMessage", "text": answer}}})
    # Like Codex, "total" runs for the whole thread and "last" is the latest request.
    spent[event["threadId"]] = spent.get(event["threadId"], 0) + 1
    count = spent[event["threadId"]]
    emit({"method": "thread/tokenUsage/updated", "params": {**event, "tokenUsage": {
        "total": {"inputTokens": 12 * count, "outputTokens": 4 * count, "totalTokens": 16 * count},
        "last": {"inputTokens": 12, "outputTokens": 4, "totalTokens": 16}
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
        assert params.get("model", "gpt-test") == "gpt-test"
        assert params["ephemeral"] and params["environments"] == [] and params["approvalPolicy"] == "never"
        if os.environ.get("CODEX_TEST_NO_DYNAMIC") and "dynamicTools" in params:
            emit({"id": message["id"], "error": {"code": -32600, "message": "unknown field dynamicTools"}})
            continue
        if any(tool.get("name") == "horizon_support_probe" for tool in params.get("dynamicTools") or []):
            # Horizon's status probe for dynamic-tool support: no thread is kept.
            result = {"thread": {"id": "probe"}}
            emit({"id": message["id"], "result": result})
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
                **event, "callId": "call-1", "namespace": None, "tool": "horizon_read_file",
                "arguments": {"path": "example.txt"}}})
            continue
        finish(event, "Ready")
        continue
    emit({"id": message["id"], "result": result})
""")
    binary.chmod(0o700)
    registry = ProviderRegistry({"HORIZON_CODEX_BIN": str(binary), "OPENAI_API_KEY": "test-key",
                                 "CODEX_TEST_LOG": str(tmp_path / "codex.log"), "PATH": os.environ.get("PATH", ""),
                                 "CODEX_API_KEY": "test-key", "HORIZON_GMAIL_REFRESH_TOKEN": "test-gmail",
                                 "HORIZON_GITHUB_NOTIFICATIONS_TOKEN": "test-github", **extra})
    return registry


def _chat_starts(log):
    """Thread starts for chats; the status probe's thread start is excluded."""
    return [item for item in log if item.get("method") == "thread/start"
            and any(tool.get("name") != "horizon_support_probe" for tool in item["params"].get("dynamicTools") or [])]


def _probe_starts(log):
    return [item for item in log if item.get("method") == "thread/start"
            and [tool.get("name") for tool in item["params"].get("dynamicTools") or []] == ["horizon_support_probe"]]


async def test_codex_status_probe_uses_the_chat_thread_shape(tmp_path, codex_registry):
    status = await codex_registry.codex.describe(refresh=True)
    assert status["connection"] == "connected"
    log = [json.loads(line) for line in (tmp_path / "codex.log").read_text().splitlines()]
    [probe] = _probe_starts(log)
    params = probe["params"]
    assert params["serviceTier"] == "default" and params["cwd"]
    assert params["baseInstructions"] == "You are Horizon's assistant. Follow the developer instructions."
    assert params["ephemeral"] and params["environments"] == [] and params["approvalPolicy"] == "never"


@pytest.mark.parametrize("usable, connection, model", [({"gpt-test"}, "connected", "gpt-test"), (set(), "no_model", "")])
async def test_codex_status_never_names_a_model_the_account_cannot_use(codex_registry, monkeypatch, usable,
                                                                       connection, model):
    from horizon.codex import DEFAULT_MODEL, ModelUnavailable
    codex = codex_registry.codex

    async def probe(server, workdir, name=DEFAULT_MODEL):
        if name not in usable:
            raise ModelUnavailable("unavailable")
        return True
    monkeypatch.setattr(codex, "_dynamic_tools_supported", probe)
    status = await codex.describe(refresh=True)
    assert (status["connection"], status["model"], status["configured"]) == (connection, model, bool(model))


@pytest.mark.parametrize("uptime", [None, 5])
async def test_codex_login_does_not_clear_a_cached_upgrade_warning(codex_registry, monkeypatch, uptime):
    codex = codex_registry.codex
    if uptime is not None:  # The clock counts from boot, so an expired status must not look fresh just after one.
        monkeypatch.setattr("horizon.codex.time", SimpleNamespace(monotonic=lambda: uptime))
    codex._save_status(codex._profile(upgrade_required=True))
    rechecks = []
    original = codex._dynamic_tools_supported

    async def spy(server, workdir):
        rechecks.append(True)
        return await original(server, workdir)
    monkeypatch.setattr(codex, "_dynamic_tools_supported", spy)

    assert await codex.start_login() == "https://auth.openai.com/example"
    await codex._login
    assert codex.login_status()["succeeded"]
    # Sign-in does not advertise Codex by itself; the next status read re-checks the CLI first.
    assert codex.status["connection"] == "upgrade_required" and not rechecks
    assert (await codex.describe())["connection"] == "connected" and rechecks


async def test_codex_inconclusive_probe_is_not_advertised_as_connected(codex_registry, monkeypatch):
    codex = codex_registry.codex

    class Disconnected:
        async def request(self, method, params):
            if method == "thread/start":
                raise ProviderError("Codex app server disconnected")
            return {"account": {"type": "chatgpt"}}

    @asynccontextmanager
    async def disconnected_server():
        yield Disconnected(), "/tmp"

    monkeypatch.setattr(codex, "app_server", disconnected_server)
    status = await codex.describe(refresh=True)
    assert not status["configured"] and status["connection"] == "unavailable"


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
    starts = _chat_starts(log)
    native = [item for item in starts if "dynamicTools" in item["params"]]
    assert len(native) == 1
    turns = [item for item in log if item.get("method") == "turn/start"
             and item["params"]["threadId"] == f"thread-{starts.index(native[0])}"]
    # One kept-open server carries every model turn, and one Codex thread with native tools carries
    # both runs of the conversation: each turn sends only what is new instead of replaying it.
    assert len({item["pid"] for item in starts}) == 1
    assert len(native) == 1 and native[0]["params"]["developerInstructions"].startswith("You are Horizon")
    names = [tool["name"] for tool in native[0]["params"]["dynamicTools"]]
    # Prefixed so Codex's built-in apply_patch cannot swallow Horizon's apply_patch calls.
    assert "horizon_read_file" in names and all(name.startswith("horizon_") for name in names)
    assert [turn["params"]["input"][-1]["text"] for turn in turns] == ["tool probe", "thanks"]
    assert "outputSchema" not in turns[0]["params"]
    answer = next(item for item in log if "result" in item and "contentItems" in item["result"])
    assert "sample" in answer["result"]["contentItems"][0]["text"] and answer["result"]["success"]


def test_codex_without_dynamic_tools_is_not_advertised_as_connected(tmp_path):
    registry = _codex_registry(tmp_path, CODEX_TEST_NO_DYNAMIC="1")
    workspace = tmp_path / "workspace"
    app = create_app(tmp_path / "horizon.sqlite", workspace, registry=registry)
    with TestClient(app, base_url="http://localhost") as client:
        config = client.get("/api/config").json()
        codex = next(provider for provider in config["providers"] if provider["id"] == "codex")
        assert codex["connection"] == "upgrade_required" and not codex["configured"]
        assert codex["models"] == [] and "Update Codex" in codex["detail"]
        conversation = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.put(f"/api/conversations/{conversation}/model", json={"provider": "codex", "model": "gpt-test"})
        assert response.status_code == 422 and "Update Codex" in response.text


def test_codex_reuses_thread_as_recalled_memory_appears_and_clears(tmp_path, codex_registry, monkeypatch):
    monkeypatch.setenv("HORIZON_AUTO_MEMORY", "1")
    workspace = tmp_path / "workspace"
    app = create_app(tmp_path / "horizon.sqlite", workspace, registry=codex_registry)
    (workspace / "example.txt").write_text("sample receipt")
    store = app.state.store
    memory = store.add_memory("Prefers tabs over spaces for indentation", scope="user", source="auto",
                              kind="preference", key="topic:indentation-style")
    with TestClient(app, base_url="http://localhost") as client:
        conversation = client.post("/api/conversations", json={}).raise_for_status().json()["conversation"]["id"]
        path = f"/api/conversations/{conversation}"
        client.put(f"{path}/model", json={"provider": "codex", "model": "gpt-test"}).raise_for_status()
        goals = ["Say hello", "Use tabs for indentation on this tool probe", "thanks"]
        runs = []
        for goal in goals:
            run_id = client.post(f"{path}/runs", json={"content": goal}).raise_for_status().json()["run"]["id"]
            client.get(f"/api/runs/{run_id}/events").raise_for_status()
            run = client.get(f"/api/runs/{run_id}").raise_for_status().json()
            assert run["run"]["status"] == "completed"
            runs.append(run_id)
    assert not store.events(runs[0], kind="memories_recalled")
    assert store.events(runs[1], kind="memories_recalled")[0]["data"]["ids"] == [memory["id"]]
    assert not store.events(runs[2], kind="memories_recalled")

    log = [json.loads(line) for line in (tmp_path / "codex.log").read_text().splitlines()]
    starts = _chat_starts(log)
    [native] = [item for item in starts if "dynamicTools" in item["params"]]
    thread = f"thread-{starts.index(native)}"
    assert memory["content"] not in native["params"]["developerInstructions"]
    turns = [item for item in log if item.get("method") == "turn/start" and item["params"]["threadId"] == thread]
    inputs = [[part["text"] for part in turn["params"]["input"]] for turn in turns]
    assert [parts[-1] for parts in inputs] == goals  # No replay or new native thread.
    assert any(memory["content"] in part for part in inputs[1][:-1])
    assert all(memory["content"] not in part for part in inputs[0] + inputs[2])
    # The replacement snapshot is back to the original context, without the recalled block.
    assert inputs[2][:-1] == inputs[0][:-1] and inputs[2][0].startswith("Current Horizon context (replaces")
    [receipt] = [item for item in log if "contentItems" in (item.get("result") or {})]
    assert receipt["result"]["success"] and "sample receipt" in receipt["result"]["contentItems"][0]["text"]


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


async def test_codex_describe_and_login_convert_unexpected_errors(codex_registry, monkeypatch):
    codex = codex_registry.codex
    monkeypatch.setattr(codex, "executable", lambda: "codex")

    @asynccontextmanager
    async def broken_server():
        raise RuntimeError("protocol shape changed")
        yield

    monkeypatch.setattr(codex, "app_server", broken_server)
    status = await codex.describe(refresh=True)
    assert status["connection"] == "unavailable" and not status["configured"]

    with pytest.raises(ProviderError, match="Could not complete Codex sign-in"):
        await codex.start_login()
    await codex._login
    assert codex.login_status()["error"] == "Could not complete Codex sign-in. Try again."


async def test_codex_rate_limit_does_not_disable_native_tools():
    from horizon.codex import Codex

    class RateLimited:
        closed = False

        async def request(self, method, params):
            raise ProviderError("Codex usage limit reached")

    codex = Codex({})
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    with pytest.raises(ProviderError, match="usage limit"):
        await codex._native_turn(RateLimited(), [{"role": "user", "content": "hello"}], tools, "model")


async def test_codex_reports_an_old_cli_without_dynamic_tools():
    from horizon.codex import Codex, _rpc_error

    class Unsupported:
        async def request(self, method, params):
            raise _rpc_error({"message": "unknown field dynamicTools"})

    codex = Codex({})
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    with pytest.raises(ProviderError, match="Update Codex"):
        await codex._native_turn(Unsupported(), [{"role": "user", "content": "hello"}], tools, "model")


def test_retired_native_tools_setting_is_reported_not_ignored(caplog):
    from horizon.codex import Codex

    with caplog.at_level("WARNING", logger="horizon.codex"):
        Codex({"HORIZON_CODEX_NATIVE_TOOLS": "0"})
    assert "HORIZON_CODEX_NATIVE_TOOLS=0 is retired" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING", logger="horizon.codex"):
        Codex({})
    assert "retired" not in caplog.text



async def test_codex_reaper_rechecks_idle_state_after_acquiring_lock():
    import time

    from horizon.codex import Codex

    class Server:
        closed = False

        async def close(self):
            self.closed = True

    codex = Codex({})
    stale, current = Server(), Server()
    codex._server = stale
    codex._server_used = 0
    await codex._server_lock.acquire()
    reap = asyncio.create_task(codex._reap())
    await asyncio.sleep(0)
    codex._server, codex._server_used = current, time.monotonic()
    codex._server_lock.release()
    await reap
    assert codex._server is current and not stale.closed and not current.closed


async def test_codex_protocol_shape_errors_become_provider_errors(monkeypatch):
    from horizon.codex import Codex

    class MalformedServer:
        async def request(self, method, params):
            if method == "thread/start":
                return {}
            return {"account": {"type": "chatgpt"}}

    codex = Codex({})
    server = MalformedServer()
    monkeypatch.setattr(codex, "_shared", lambda: asyncio.sleep(0, result=server))
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    with pytest.raises(ProviderError, match="invalid protocol response"):
        await codex.complete([{"role": "user", "content": "hello"}], tools, "model", 5)


def _queued_session(messages):
    import asyncio

    from horizon.codex import _Session

    queue = asyncio.Queue()
    for message in messages:
        queue.put_nowait(message)
    return _Session("t1", "m", "", queue, "", turn_id="turn-1")


async def test_tool_call_followed_by_usage_returns_instead_of_hanging():
    import asyncio

    from horizon.codex import Codex

    call = {"id": 7, "method": "item/tool/call",
            "params": {"turnId": "turn-1", "callId": "c1", "tool": "read_file", "arguments": {"path": "a"}}}
    usage = {"method": "thread/tokenUsage/updated",
             "params": {"turnId": "turn-1", "tokenUsage": {"last": {"inputTokens": 900, "outputTokens": 20,
                                                                     "totalTokens": 920}}}}
    session = _queued_session([call, usage])
    reply = await asyncio.wait_for(Codex({})._collect(session), 5)
    assert [item["function"]["name"] for item in reply["tool_calls"]] == ["read_file"]
    assert reply["usage"]["prompt_tokens"] == 900  # The step's own usage, not left for the next step.

    # The next step skips a late usage update from the step before and reports its own.
    session.pending, session.resumed = [], True
    done = {"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed"}}}
    answer = {"method": "item/completed", "params": {"turnId": "turn-1",
                                                      "item": {"type": "agentMessage", "text": "Done"}}}
    late = json.loads(json.dumps(usage))
    own = json.loads(json.dumps(usage))
    own["params"]["tokenUsage"]["last"]["inputTokens"] = 1500
    for message in (late, answer, own, done):
        session.queue.put_nowait(message)
    reply = await asyncio.wait_for(Codex({})._collect(session, continuing=True), 5)
    assert reply["content"] == "Done" and reply["usage"]["prompt_tokens"] == 1500


async def test_spaced_usage_notices_do_not_extend_tool_call_deadline(monkeypatch):
    import asyncio

    import horizon.codex as codex

    monkeypatch.setattr(codex, "TOOL_CALL_GRACE", 0.2)
    call = {"id": 7, "method": "item/tool/call",
            "params": {"turnId": "turn-1", "callId": "c1", "tool": "read_file", "arguments": {}}}
    usage = {"method": "thread/tokenUsage/updated", "params": {"turnId": "turn-1", "tokenUsage": {}}}
    session = _queued_session([call])

    async def notices():
        for _ in range(5):
            await asyncio.sleep(0.12)
            session.queue.put_nowait(usage)

    producer = asyncio.create_task(notices())
    started = asyncio.get_running_loop().time()
    reply = await codex.Codex({})._collect(session)
    elapsed = asyncio.get_running_loop().time() - started
    await producer
    assert len(reply["tool_calls"]) == 1
    assert elapsed < 0.35


async def test_app_server_close_bounds_wait_and_context_cleans_workdir(monkeypatch):
    import asyncio

    import horizon.codex as codex

    monkeypatch.setattr(codex, "PROCESS_WAIT_TIMEOUT", 0.01)
    class Process:
        returncode = None

        def kill(self):
            pass

        async def wait(self):
            await asyncio.Event().wait()

    class Reader:
        def cancel(self):
            pass

        def __await__(self):
            async def done():
                return None
            return done().__await__()

    server = object.__new__(codex.AppServer)
    server._reader = Reader()
    server.process = Process()
    await asyncio.wait_for(server.close(), 0.2)

    class SlowClose:
        async def close(self):
            await asyncio.sleep(0.02)

    provider = codex.Codex({})
    workdir = tempfile.TemporaryDirectory()
    path = workdir.name

    async def spawn():
        return SlowClose(), workdir

    monkeypatch.setattr(provider, "_spawn", spawn)
    async with provider.app_server():
        pass
    assert not os.path.exists(path)


async def test_discard_server_cleans_workdir_when_close_raises():
    import horizon.codex as codex

    class RaisingClose:
        async def close(self):
            raise RuntimeError("close failed")

    provider = codex.Codex({})
    workdir = tempfile.TemporaryDirectory()
    path = workdir.name
    provider._server, provider._workdir = RaisingClose(), workdir

    with pytest.raises(RuntimeError, match="close failed"):
        await provider._discard_server()
    assert not os.path.exists(path)


def test_threads_are_not_shared_by_conversations_that_only_end_alike():
    from horizon.codex import _history_key

    one = [{"role": "user", "content": "fix it"}, {"role": "assistant", "content": "Which file?"},
           {"role": "user", "content": "go"}]
    two = [{"role": "user", "content": "add docs"}, {"role": "assistant", "content": "Sure?"},
           {"role": "user", "content": "go"}]
    assert _history_key(one) != _history_key(two) and _history_key(one) == _history_key(list(one))
    # In a tool run, call ids name the run, so trimming older messages keeps the key.
    calls = [{"role": "user", "content": "go"},
             {"role": "assistant", "content": "", "tool_calls": [{"id": "call_abc_chat_0"}]},
             {"role": "tool", "tool_call_id": "call_abc_chat_0", "content": "x"},
             {"role": "assistant", "content": "", "tool_calls": [{"id": "call_abc_chat_1"}]}]
    other_run = [dict(item) for item in calls]
    other_run[3] = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_def_chat_1"}]}
    assert _history_key([calls[0], calls[3]]) == _history_key(calls[:1] + calls[3:])
    assert _history_key(calls) != _history_key(other_run)


async def test_released_thread_answers_waiting_calls_and_never_hangs(monkeypatch):
    import asyncio

    import horizon.codex as codex

    monkeypatch.setattr(codex, "RELEASE_TIMEOUT", 0.2)

    class Silent:
        closed = False

        def __init__(self):
            self.responses = []

        def unsubscribe(self, thread_id):
            pass

        async def respond(self, ident, result):
            self.responses.append((ident, result["success"]))

        async def request(self, method, params=None):
            await asyncio.Event().wait()  # Never answered.

    provider, server = codex.Codex({}), Silent()
    session = _queued_session([])
    session.pending = [{"id": 3}, {"id": 4}]
    provider._forget(server, session)
    await asyncio.wait_for(asyncio.gather(*provider._background), 2)
    assert server.responses == [(3, False), (4, False)] and session.pending == []


async def test_close_stops_the_child_before_waiting_on_release_tasks():
    import asyncio

    import horizon.codex as codex

    provider, stopped = codex.Codex({}), asyncio.Event()

    class Server:
        async def close(self):
            stopped.set()

    provider._server = Server()
    provider._in_background(stopped.wait())  # A release that only ends once the child is gone.
    await asyncio.wait_for(provider.close(), 2)


def test_withdrawn_context_or_history_starts_a_fresh_thread():
    from horizon.codex import _digest, _Session, _withdrawn, Codex

    memory = "Rules\nMemory: tests pass (verified)\nReceipts: []"
    assert _withdrawn(memory, "Rules\nReceipts: []")  # A removed verification memory.
    assert not _withdrawn(memory, "Rules\nMemory: tests pass (verified)\nReceipts: [1]")  # Rewritten in place.
    assert not _withdrawn(memory, memory + "\nPlan: step 2")  # Only added.
    history = [{"role": "user", "content": "go"}]
    session = _Session("t1", "m", "", None, memory, digest=_digest(history))
    anchor = {"role": "assistant", "content": "Which file?"}
    assert not Codex._stale(session, memory, history, anchor)
    assert Codex._stale(session, "Rules\nReceipts: []", history, anchor)
    assert Codex._stale(session, memory, [{"role": "user", "content": "go (edited)"}], anchor)


def test_tool_results_only_answer_the_run_that_owns_the_thread():
    from horizon.codex import _digest, _Session, Codex

    session = _Session("t1", "m", "", None, "", digest=_digest([]), owner="call_aaa_chat", pending=[{"id": 1}])
    mine = {"role": "assistant", "tool_calls": [{"id": "call_aaa_chat_3"}]}
    theirs = {"role": "assistant", "tool_calls": [{"id": "call_bbb_chat_3"}]}
    mixed = {"role": "assistant", "tool_calls": [{"id": "call_aaa_chat_3"}, {"id": "call_bbb_chat_4"}]}
    assert not Codex._stale(session, "", [], mine)
    assert Codex._stale(session, "", [], theirs) and Codex._stale(session, "", [], mixed)


def test_nonzero_exit_is_reported_to_codex_as_failure():
    from horizon.codex import _failed

    assert _failed(json.dumps({"returncode": 1, "stdout": "1 failed"}))
    assert _failed(json.dumps({"timed_out": True})) and _failed(json.dumps({"outcome": "failed"}))
    assert not _failed(json.dumps({"returncode": 0, "stdout": "ok"})) and not _failed("plain text")


def test_codex_thread_reuse_requires_conversation_agent_and_instruction_identity():
    import asyncio

    from horizon.codex import Codex, _Session, _history_key, _instructions_hash, _tools_key
    from horizon.codex import _digest

    provider = Codex({})
    history = [{"role": "user", "content": "first"},
               {"role": "assistant", "content": "answer"},
               {"role": "user", "content": "follow up"}]
    system = "Developer instructions"
    binding = ("conversation-1", "reviewer", "reviewer")
    session = _Session("thread-1", "model", _tools_key([]), asyncio.Queue(), system,
                       anchor=("text", "answer"), user_key=_history_key(history[:1]),
                       digest=_digest(history[:1]), binding=binding,
                       instructions_hash=_instructions_hash(system))
    provider._sessions.append(session)

    assert provider._resume(history, [], "model", binding, _instructions_hash(system))[0] is session
    session.busy = False
    assert provider._resume(history, [], "model", binding,
                            _instructions_hash(system + "\nrepair handoff"))[0] is None
    assert provider._resume(history, [], "model", ("conversation-2", "reviewer", "reviewer"),
                            _instructions_hash(system))[0] is None
    assert provider._resume(history, [], "model", ("conversation-1", "other-agent", "other-agent"),
                            _instructions_hash(system))[0] is None
    assert provider._resume(history, [], "model", binding, _instructions_hash("Changed instructions"))[0] is None
    assert provider._resume(history, [], "model")[0] is None


async def test_codex_timeout_retires_a_server_that_fails_health_check(monkeypatch):
    import asyncio

    import horizon.codex as codex_module
    from horizon.codex import Codex

    monkeypatch.setattr(codex_module, "HEALTH_CHECK_TIMEOUT", 0.01)

    class SilentServer:
        closed = False

        async def request(self, method, params=None):
            await asyncio.Event().wait()

        async def close(self):
            self.closed = True

    provider = Codex({})
    server = SilentServer()
    provider._server = server

    async def never_finishes(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(provider, "_native_turn", never_finishes)
    with pytest.raises(ProviderError, match="timed out"):
        await provider.complete([{"role": "user", "content": "hello"}], [{"type": "function"}], "m", 0.01)
    assert provider._server is None and server.closed
    await provider.close()


async def test_token_usage_counts_every_update_once():
    import asyncio

    from horizon.codex import Codex

    def update(last, total):
        return {"method": "thread/tokenUsage/updated", "params": {"turnId": "turn-1", "tokenUsage": {
            "last": {"inputTokens": last - 10, "outputTokens": 10, "totalTokens": last},
            "total": {"inputTokens": total - 20, "outputTokens": 20, "totalTokens": total}}}}

    answer = {"method": "item/completed", "params": {"turnId": "turn-1",
                                                      "item": {"type": "agentMessage", "text": "Done"}}}
    done = {"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed"}}}
    session = _queued_session([update(100, 100), update(150, 250), answer, done])
    reply = await asyncio.wait_for(Codex({})._collect(session), 5)
    # Both requests count; the prompt size is the latest request's, for Runtime's chars-per-token estimate.
    assert reply["usage"] == {"prompt_tokens": 140, "completion_tokens": 20, "total_tokens": 250, "requests": 2}
    session.turn_id = "turn-1"
    for message in (update(60, 310), answer, done):
        session.queue.put_nowait(message)
    reply = await asyncio.wait_for(Codex({})._collect(session), 5)
    assert reply["usage"]["total_tokens"] == 60  # Only what this reply spent.


async def test_reply_without_tools_tells_codex_not_to_try_its_own(monkeypatch):
    import asyncio

    from horizon.codex import Codex

    starts = []

    class Server:
        closed = True

        def subscribe(self, thread_id):
            return asyncio.Queue()

        def unsubscribe(self, thread_id):
            pass

        async def request(self, method, params=None):
            if method == "thread/start":
                starts.append(params)
            return {"thread": {"id": "t"}, "turn": {"id": "turn-1"}}

    async def collect(session):
        return {"content": "Done", "usage": {}}

    codex = Codex({})
    monkeypatch.setattr(codex, "_collect", collect)
    history = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "read"},
               {"role": "assistant", "content": "", "tool_calls": [
                   {"id": "call-1", "function": {"name": "read_file", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "call-1", "content": "file contents"},
               {"role": "user", "content": "answer from that"}]
    await codex._single_turn(Server(), history, "m")
    instructions = starts[-1]["developerInstructions"]
    assert instructions.startswith("Be brief.") and "No tools are available" in instructions


async def test_toolless_json_reply_without_tool_history_gets_no_extra_note(monkeypatch):
    import asyncio

    from horizon.codex import Codex

    starts = []

    class Server:
        closed = True

        def subscribe(self, thread_id):
            return asyncio.Queue()

        def unsubscribe(self, thread_id):
            pass

        async def request(self, method, params=None):
            if method == "thread/start":
                starts.append(params)
            return {"thread": {"id": "t"}, "turn": {"id": "turn-1"}}

    async def collect(session):
        return {"content": '{"problems": []}', "usage": {}}

    codex = Codex({})
    monkeypatch.setattr(codex, "_collect", collect)
    await codex._single_turn(Server(), [{"role": "system", "content": "Return only JSON."},
                                        {"role": "user", "content": "review"}], "m")
    assert starts[0]["developerInstructions"] == "Return only JSON."


def test_cached_tokens_are_reported_per_reply_and_only_when_codex_sends_them():
    from horizon.codex import _absorb_usage, _take_usage

    def counts(total, cached):
        return {"inputTokens": total - 10, "cachedInputTokens": cached, "outputTokens": 10, "totalTokens": total}

    session = _queued_session([])
    assert _take_usage(session, None) == {"requests": 0}  # The numbers have not arrived yet.
    _absorb_usage(session, {"last": counts(100, 0), "total": counts(100, 0)})
    assert _take_usage(session, 90)["cached_tokens"] == 0  # Codex said none, which is not the same as not saying.
    _absorb_usage(session, {"last": counts(150, 80), "total": counts(250, 80)})
    _absorb_usage(session, {"last": counts(150, 80), "total": counts(250, 80)})  # A repeat is not a request.
    _absorb_usage(session, {"last": counts(200, 140), "total": counts(450, 220)})
    usage = _take_usage(session, 190)
    assert (usage["total_tokens"], usage["cached_tokens"], usage["requests"]) == (350, 220, 2)

    session = _queued_session([])
    _absorb_usage(session, {"last": counts(100, 40)})  # Without a running total, the updates are added up.
    _absorb_usage(session, {"last": counts(120, 90)})
    assert _take_usage(session, 110)["cached_tokens"] == 130

    session = _queued_session([])
    total_without_cache = {key: value for key, value in counts(100, 0).items() if key != "cachedInputTokens"}
    _absorb_usage(session, {"last": counts(100, 40), "total": total_without_cache})
    assert _take_usage(session, 90)["cached_tokens"] == 40


def test_usage_drops_impossible_cached_token_counts():
    from horizon.providers import _usage

    assert "cached_tokens" not in _usage({"prompt_tokens": 100, "completion_tokens": 10,
                                          "total_tokens": 110, "cached_tokens": 120})
    assert "cached_tokens" not in _usage({"cached_tokens": 1})
    # Codex reports cached tokens over all requests in a reply, while prompt_tokens is only the last request.
    assert _usage({"prompt_tokens": 90, "completion_tokens": 10,
                   "total_tokens": 200, "cached_tokens": 100})["cached_tokens"] == 100


async def test_identical_runs_never_share_a_codex_thread():
    import asyncio

    from horizon.codex import Codex, RUN_ID, THREAD_BINDING, _instructions_hash

    class Server:
        closed = False

        def __init__(self):
            self.count, self.responses = 0, []

        def subscribe(self, thread_id):
            return asyncio.Queue()

        def unsubscribe(self, thread_id):
            pass

        async def respond(self, ident, result):
            self.responses.append((ident, result["contentItems"][0]["text"]))

        async def request(self, method, params=None):
            if method == "thread/start":
                self.count += 1
                return {"thread": {"id": f"thread-{self.count}"}}
            return {"turn": {"id": "turn-1"}}

    provider, server = Codex({}), Server()
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    prompt = [{"role": "system", "content": "S"}, {"role": "user", "content": "same prompt"}]
    binding = ("conversation-1", "default", None, _instructions_hash("S"))

    async def first_step(run_id):
        RUN_ID.set(run_id)
        THREAD_BINDING.set(binding)
        task = asyncio.ensure_future(provider._native_turn(server, prompt, tools, "m"))
        while not provider._sessions or provider._sessions[-1].run_id != run_id:
            await asyncio.sleep(0)
        session = provider._sessions[-1]
        await asyncio.sleep(0)
        session.queue.put_nowait({"id": 10 + len(provider._sessions), "method": "item/tool/call", "params": {
            "turnId": "turn-1", "callId": "c", "tool": "read_file", "arguments": "{}"}})
        return await asyncio.wait_for(task, 5)

    a, b = await asyncio.gather(asyncio.create_task(first_step("a")), asyncio.create_task(first_step("b")))
    assert {s.thread_id for s in provider._sessions} == {"thread-1", "thread-2"}
    assert {s.run_id for s in provider._sessions} == {"a", "b"}
    # Run b's follow-up carries the same transcript shape as a's; it may only match b's own thread.
    for run_id, reply in (("b", b), ("a", a)):
        RUN_ID.set(run_id)
        THREAD_BINDING.set(binding)
        history = [prompt[1], {"role": "assistant", "content": "", "tool_calls": reply["tool_calls"]},
                   {"role": "tool", "tool_call_id": reply["tool_calls"][0]["id"], "content": "x"}]
        session, _, _ = provider._resume(history, tools, "m", binding[:3], binding[3])
        assert session.run_id == run_id
        session.busy = False
    RUN_ID.set("c")
    assert provider._resume(history, tools, "m", binding[:3], binding[3]) == (None, None, None)


async def test_a_tool_call_that_comes_late_does_not_run_and_codex_is_told_to_ask_again():
    from horizon.codex import Codex

    class Server:
        def __init__(self):
            self.responses = []

        async def respond(self, ident, result):
            self.responses.append((ident, result["success"], result["contentItems"][-1]["text"]))
            if ident == 2:  # One more comes while this one is refused.
                session.queue.put_nowait(call(4, "d.py"))
            if ident == 1:  # The next call of the reply comes once the one before is answered.
                session.queue.put_nowait(call(3, "c.py"))

    def call(ident, path):
        return {"id": ident, "method": "item/tool/call", "params": {
            "turnId": "turn-1", "callId": f"c{ident}", "tool": "horizon_write_file", "arguments": {"path": path}}}
    session, server, provider = _queued_session([call(1, "a.py")]), Server(), Codex({})
    first = await provider._collect(session)
    assert [item["function"]["arguments"] for item in first["tool_calls"]] == ['{"path": "a.py"}']
    session.queue.put_nowait(call(2, "b.py"))  # While Horizon works on the first, and the owner says to stop.
    anchor = {"role": "assistant", "tool_calls": [{"id": "call_run_chat_0"}]}
    result = {"role": "tool", "tool_call_id": "call_run_chat_0", "content": "{}"}
    await provider._advance(server, session, [result], session.system, anchor, "Do not write b.py")
    second = await provider._collect(session, continuing=True)
    assert [item[:2] for item in server.responses] == [(2, False), (4, False), (1, True)]
    assert "ask for it again" in server.responses[0][2] and server.responses[2][2] == "Do not write b.py"
    assert [item["function"]["arguments"] for item in second["tool_calls"]] == ['{"path": "c.py"}']


@pytest.mark.parametrize("late", ["", "during the tool", "after the tool", "during the last prompt", "and the answer needs a second try",
                                  "and many threads are open"])
async def test_a_run_out_of_tool_calls_is_not_complete_when_a_late_call_was_left_undone(tmp_path, late):
    from horizon.codex import Codex
    from horizon.providers import Provider
    from horizon.runtime import Runtime
    from horizon.store import Store
    from horizon.tools import Toolbox

    class Server:
        closed = False

        def __init__(self):
            self.queues, self.told, self.answers = {}, [], []

        def subscribe(self, thread_id):
            return self.queues.setdefault(thread_id, asyncio.Queue())

        def unsubscribe(self, thread_id):
            pass

        async def respond(self, ident, result):
            self.answers.append((ident, result["success"]))

        def send(self, thread, method, **params):
            self.queues[thread].put_nowait({"method": method, "params": {"turnId": thread, **params}})

        def call(self, ident, name, **arguments):
            self.queues["1"].put_nowait({"id": ident, "method": "item/tool/call", "params": {
                "turnId": "1", "callId": str(ident), "tool": "horizon_" + name, "arguments": arguments}})

        def spend(self, thread, tokens):
            self.send(thread, "thread/tokenUsage/updated", tokenUsage={"last": {
                "inputTokens": tokens - 5, "outputTokens": 5, "totalTokens": tokens}})

        async def request(self, method, params):
            if method == "thread/start":
                return {"thread": {"id": str(len(self.queues) + 1)}}
            if method == "turn/start":
                thread = params["threadId"]
                self.told.append(params["input"][-1]["text"])
                if thread == "1":
                    self.call(1, "read_file", path="a.txt")
                    if late == "after the tool":
                        asyncio.get_running_loop().call_later(0.12, lambda: self.call(2, "write_file", path="b.txt", content="b"))
                else:
                    self.spend(thread, 100)
                    failed = "second try" in late and thread == "2"
                    self.send(thread, "item/completed", item={"type": "agentMessage", "text": "" if failed else "I read it."})
                    self.send(thread, "turn/completed", turn={"id": thread, "status": "completed"})
                return {"turn": {"id": thread}}
            return {}

    class Box(Toolbox):
        async def execute(self, name, arguments):
            if late.startswith(("during the tool", "and")):
                server.call(2, "write_file", path="b.txt", content="b")
            if "threads" in late:  # More than are kept, and this run's is the oldest.
                codex._sessions += [_queued_session([]) for _ in range(9)]
            server.spend("1", 1_000)
            return await super().execute(name, arguments)

    server, codex = Server(), Codex({})

    async def shared():
        return server
    codex._shared = shared
    box = Box(tmp_path / "files")
    box.workspace.mkdir(exist_ok=True)
    (box.workspace / "a.txt").write_text("a")
    store = Store(tmp_path / "db.sqlite3")
    runtime = Runtime(store, box, Provider("codex", model="m", env={}, codex=codex, timeout=5),
                      auto_memory=False, post_task_check=False)
    context = runtime._context

    async def prompt(run_id, messages, config, provider=None, tools=None, trimmed=None):
        if "prompt" in late and not tools:
            server.call(2, "write_file", path="b.txt", content="b")
        return await context(run_id, messages, config, provider, tools, trimmed)
    runtime._context, runtime._retry_wait = prompt, lambda config, exc, attempt: None if attempt > 1 else 0
    run_id = runtime.start(store.create_conversation()["id"], "Read a.txt and write b.txt",
                           config={"budgets": {"tool_calls": 1}, "allow_web": False})["id"]
    await asyncio.wait_for(runtime.tasks[run_id], 5)
    await asyncio.gather(*codex._background)
    assert store.get_run(run_id)["status"] == ("incomplete" if late else "completed")
    assert ("did not run, and no more calls are allowed" in server.told[-1]) is bool(late)
    assert not (box.workspace / "b.txt").exists()
    assert server.answers == ([(1, False), (2, False)] if late else [(1, False)])
    # The numbers of the first reply came after it. They count all the same.
    usage = [step["result"]["usage"] for step in runtime.ledger.steps(run_id)
             if step["kind"] == "model" and step["status"] == "succeeded"]
    assert sum(item.get("total_tokens", 0) for item in usage) == 1_100 and usage[-1]["prompt_tokens"] == 95
    assert not codex._left


def test_thread_ending_on_an_answer_may_continue_in_a_later_run_but_mid_run_threads_may_not():
    from horizon.codex import RUN_ID, Codex, _Session, _history_key

    from horizon.codex import _instructions_hash

    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Done"},
               {"role": "user", "content": "more"}]
    provider = Codex({})
    session = _Session("t1", "m", "[]", None, "", anchor=("text", "Done"), user_key=_history_key(history[:1]),
                       run_id="a", binding=("conversation-1", "default", None),
                       instructions_hash=_instructions_hash(""))
    provider._sessions.append(session)
    RUN_ID.set("b")
    binding = session.binding
    instruction_hash = session.instructions_hash
    assert provider._resume(history, [], "m", binding, instruction_hash)[0] is session and session.run_id == "b"
    session.busy, session.run_id, session.anchor, session.pending = False, "a", ("calls", []), [{"id": 1}]
    assert provider._resume(history, [], "m", binding, instruction_hash)[0] is None

def test_codex_does_not_match_the_same_transcript_across_conversations():
    from horizon.codex import THREAD_SCOPE, Codex, _Session, _history_key

    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Done"},
               {"role": "user", "content": "more"}]
    provider = Codex({})
    session = _Session("t1", "m", "[]", None, "", anchor=("text", "Done"),
                       user_key=_history_key(history[:1]), scope=("private-chat",))
    provider._sessions.append(session)
    token = THREAD_SCOPE.set(("different-chat",))
    try:
        assert provider._resume(history, [], "m", None, "")[0] is None
    finally:
        THREAD_SCOPE.reset(token)


def test_live_receipts_can_change_without_reusing_withdrawn_guidance():
    from horizon.codex import Codex, _digest, _protected_context, _Session

    documents = "AGENTS.md (project guidance):\nPrivate first paragraph\n\nPrivate second paragraph"
    receipts = "Recent action receipts: []"
    protected = _protected_context([documents, receipts])
    session = _Session("t", "m", "[]", None, "system", digest=_digest([]), protected_context=protected)
    anchor = {"role": "assistant", "content": "answer"}
    assert not Codex._stale(session, "system", [], anchor, _protected_context([documents, "Recent action receipts: [1]"]))
    assert Codex._stale(session, "system", [], anchor, _protected_context([receipts]))
    assert Codex._stale(session, "system", [], anchor, _protected_context([documents.rsplit("\n", 1)[0], receipts]))


async def test_usage_is_read_fresh_and_fails_when_missing(codex_registry, monkeypatch):
    assert (await codex_registry.codex.usage())[0]["used_percent"] == 20
    for windows in ([], [{"used_percent": 5}, {"used_percent": -1}], [{"used_percent": float("nan")}]):
        monkeypatch.setattr("horizon.codex._rate_windows", lambda limits: windows)
        with pytest.raises(ProviderError, match="did not report its usage"):
            await codex_registry.codex.usage()
