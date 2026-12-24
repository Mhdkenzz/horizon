"""Exercise LM Studio's OpenAI-compatible protocol on an ephemeral loopback server."""

import asyncio
import json
from contextlib import asynccontextmanager, suppress

import httpx
import pytest

from horizon import providers
from horizon.api import create_app
from horizon.evaluation import _profile
from horizon.profiles import SMALL_MODEL_GUIDANCE, SMALL_MODEL_TOOLS, resolve_profile
from horizon.providers import Provider, ProviderError, ProviderLimit, ProviderRegistry
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox


@asynccontextmanager
async def serve(respond):
    requests, tasks = [], set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            lines = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            method, path, _ = lines[0].split()
            headers = {key.lower(): value.strip() for key, value in (line.split(":", 1) for line in lines[1:] if line)}
            raw = await reader.readexactly(int(headers.get("content-length", "0")))
            request = (method, path, headers, json.loads(raw) if raw else None)
            requests.append(request)
            await respond(writer, request)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # The client can close early on timeout, [DONE], or a size cap.
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            tasks.discard(task)

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        address = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            yield address, requests
        finally:
            active = list(tasks)
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)


async def send(writer, data):
    writer.write(data)
    await writer.drain()


async def begin(writer, media="text/event-stream; charset=utf-8", status="200 OK"):
    await send(writer, f"HTTP/1.1 {status}\r\nContent-Type: {media}\r\nConnection: close\r\n\r\n".encode())


async def send_json(writer, data, status="200 OK"):
    await begin(writer, "application/json", status)
    await send(writer, json.dumps(data).encode())


def sse(data, sep=b"\n"):
    return b"data: " + json.dumps(data, ensure_ascii=False).encode() + sep * 2


def delta(fields, finish=None):
    return sse({"choices": [{"index": 0, "delta": fields, "finish_reason": finish}]})


def call(index, *, id_=None, **function):
    return {"index": index, "id": id_, "type": "function", "function": function}


DONE = b"data: [DONE]\n\n"
HEARTBEAT = b": heartbeat\n\nevent: ping\ndata: not JSON\n\n"
USER = [{"role": "user", "content": "hello"}]


def local(endpoint, **settings):
    return Provider("lmstudio", env={"LMSTUDIO_ENDPOINT": endpoint + "/v1", "LMSTUDIO_MODEL": "test-model", **settings})


@pytest.mark.asyncio
async def test_sse_request_and_response_normalization(tmp_path):
    async def respond(writer, _):
        await begin(writer)
        await send(writer, b"\xef\xbb\xbf: cold start\r\n\r")
        # Multi-line event, mixed CRLF/CR/LF; the UTF-8 code point is split across TCP writes.
        await send(writer, b'\ndata: {"choices":\rdata: [{"index":0,"delta":{"content":"Hi \xc3')
        await asyncio.sleep(0.03)
        await send(writer, b'\xa9"}}]}\r\n\r\n')
        await send(writer, delta({"reasoning_content": "private thought"}) + delta({"content": "!"}))
        await send(writer, delta({"tool_calls": [call(1, id_="call_b", name="s", arguments="{"),
                                                    call(0, id_="call_", name="look", arguments='{"x":')]}))
        await send(writer, delta({"tool_calls": [call(0, id_="a", name="up", arguments="1}"),
                                                    call(1, name="um", arguments="}")]}))
        await send(writer, delta({}, "tool_calls") + sse({"choices": [], "usage": {"prompt_tokens": 11,
                                  "completion_tokens": 5, "ignored": 50}}) + DONE)

    profile = tmp_path / "profiles.json"
    profile.write_text(json.dumps([{"provider": "lmstudio", "model": "other/*", "output_tokens": 777,
                                    "context_tokens": 4096, "temperature": 0.3, "keep_alive": "1h"}]))
    async with serve(respond) as (address, requests):
        provider = local(address, LMSTUDIO_API_KEY="test-key", LMSTUDIO_TTL="3601", HORIZON_MODEL_PROFILES=str(profile),
                         OPENAI_TOKEN_FIELD="max_completion_tokens", OPENAI_MAX_TOKENS="99")
        tools = [{"type": "function", "function": {"name": "lookup"}}]
        messages = [{"role": "developer", "content": "reference"}, *USER,
                    {"role": "tool", "name": "old", "tool_call_id": "prior", "content": "result"}]
        result = await provider.complete(messages, tools, model="other/model")

    [(method, path, headers, body)] = requests
    assert (method, path) == ("POST", "/v1/chat/completions")
    assert headers["authorization"] == "Bearer test-key" and headers["accept"] == "text/event-stream"
    assert body["model"] == "other/model" and body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["ttl"] == 3601 and not ({"keep_alive", "think", "options", "max_completion_tokens"} & body.keys())
    assert body["max_tokens"] == 777 and body["temperature"] == 0.3
    assert body["tools"] == tools and body["tool_choice"] == "auto"
    assert [item["role"] for item in body["messages"]] == ["user", "tool"]
    assert "reference" in body["messages"][0]["content"] and "name" not in body["messages"][1]
    assert result == {"role": "assistant", "content": "Hi é!", "refused": False, "finish_reason": "tool_calls",
                      "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}, "tool_calls": [
        {"id": "call_a", "type": "function", "function": {"name": "lookup", "arguments": '{"x":1}'}},
        {"id": "call_b", "type": "function", "function": {"name": "sum", "arguments": "{}"}},
    ]}


@pytest.mark.asyncio
async def test_cold_start_can_exceed_idle_and_reasoning_and_tool_deltas_keep_stream_alive():
    async def respond(writer, _):
        await begin(writer)
        await send(writer, delta({"role": "assistant", "content": ""}) + HEARTBEAT)
        await asyncio.sleep(1.20)  # Above idle, below first-token deadline.
        await send(writer, delta({"reasoning_content": "thought one"}))
        await asyncio.sleep(0.55)
        await send(writer, delta({"reasoning": "thought two"}))
        await asyncio.sleep(0.55)
        await send(writer, delta({"tool_calls": [call(0, id_="c1", name="lookup")]}))
        await asyncio.sleep(0.55)
        await send(writer, delta({"tool_calls": [call(0, arguments="{}")]}))
        await asyncio.sleep(0.55)
        await send(writer, delta({}, "tool_calls") + DONE)

    async with serve(respond) as (address, requests):
        provider = local(address, LMSTUDIO_FIRST_TOKEN_TIMEOUT="2", LMSTUDIO_IDLE_TIMEOUT="1")
        result = await provider.complete(USER)
    assert result["content"] == "" and result["tool_calls"][0]["function"]["arguments"] == "{}"
    assert "ttl" not in requests[0][3] and "authorization" not in requests[0][2]


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "error"), [
    ("headers", "first-token deadline"), ("first", "first-token deadline"),
    ("idle", "stream idle timeout"), ("overall", "Provider request timed out"),
])
async def test_distinct_deadlines_even_while_server_sends_heartbeats(mode, error):
    async def respond(writer, _):
        if mode == "headers":
            await asyncio.sleep(3)
        await begin(writer)
        if mode == "idle":
            await send(writer, delta({"reasoning_content": "started"}))
        for _ in range(18):
            frame = HEARTBEAT + delta({"role": "assistant", "content": ""})
            frame += sse({"choices": [], "usage": {"prompt_tokens": 5}})
            if mode == "overall":
                frame += delta({"content": "still generating"})
            await send(writer, frame)
            await asyncio.sleep(0.10)
        await send(writer, delta({"content": "finished"}, "stop") + DONE)

    async with serve(respond) as (address, _):
        provider = local(address, LMSTUDIO_FIRST_TOKEN_TIMEOUT="2" if mode in {"idle", "overall"} else "1",
                         LMSTUDIO_IDLE_TIMEOUT="1", LMSTUDIO_TIMEOUT="1" if mode == "overall" else "5")
        with pytest.raises(ProviderError, match=error):
            await provider.complete(USER)


@pytest.mark.asyncio
@pytest.mark.parametrize(("frames", "media", "status", "error_type", "message"), [
    (b"", "application/json", "401 Unauthorized", ProviderError, "HTTP 401"),
    (b"", "application/json", "200 OK", ProviderError, "did not return an SSE"),
    (b"data: broken\n\n", "text/event-stream", "200 OK", ProviderError, "invalid SSE JSON"),
    (sse({"error": "private server info"}), "text/event-stream", "200 OK", ProviderError, "chat stream"),
    (delta({"content": "partial"}, "stop"), "text/event-stream", "200 OK", ProviderError, r"before \[DONE\]"),
    (delta({"reasoning_content": "only thoughts"}, "length") + DONE, "text/event-stream", "200 OK",
     ProviderLimit, "output limit"),
    (b":" + b"a" * 130, "text/event-stream", "200 OK", ProviderError, "size limit"),
    (b": heartbeat\n\n" * 25, "text/event-stream", "200 OK", ProviderError, "size limit"),
])
async def test_bounded_stream_failures(monkeypatch, frames, media, status, error_type, message):
    monkeypatch.setattr(providers, "MAX_LINE_BYTES", 128)
    monkeypatch.setattr(providers, "MAX_RESPONSE_BYTES", 256)

    async def respond(writer, _):
        await begin(writer, media, status)
        await send(writer, frames)

    async with serve(respond) as (address, _):
        with pytest.raises(error_type, match=message) as exc:
            await local(address).complete(USER)
        assert "private server info" not in str(exc.value)


@pytest.mark.asyncio
async def test_settings_api_discovers_and_saves_lmstudio_default_without_env_model(tmp_path):
    async def respond(writer, request):
        _, path, _, _ = request
        data = {"data": [{"id": "zed"}, {"id": "lab/alpha"}, {}, None, {"id": "zed"},
                         {"id": "lab/text-embedding-nomic"}]} if path == "/v1/models" else {}
        await send_json(writer, data)

    profile = tmp_path / "profiles.json"
    profile.write_text(json.dumps([{"provider": "lmstudio", "model": "lab/*", "first_token_timeout": 40,
                                    "idle_timeout": 16, "timeout": 110}]))
    async with serve(respond) as (address, requests):
        registry = ProviderRegistry({"HORIZON_PROVIDER": "lmstudio", "LMSTUDIO_ENDPOINT": address + "/v1/chat/completions/",
                                     "LMSTUDIO_API_KEY": "private-key", "OLLAMA_ENDPOINT": address,
                                     "HORIZON_MODEL_PROFILES": str(profile), "HORIZON_CODEX_BIN": str(tmp_path / "no-codex")})
        assert registry.get_config("lmstudio")["api_key"] == "********"
        assert "LMSTUDIO_API_KEY" not in registry.codex.env
        app = create_app(tmp_path / "state.sqlite3", tmp_path / "workspace", registry=registry)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            response = await client.get("/api/config")
            config = response.json()
            entry = next(item for item in config["providers"] if item["id"] == "lmstudio")
            assert config["default_provider"] == "lmstudio" and entry["configured"]
            assert entry["label"] == "LM Studio" and entry["models"] == ["lab/alpha", "zed"]
            assert entry["default_model"] == "" and entry["model_profile"]["first_token_timeout"] == 600
            assert "private-key" not in response.text
            response = await client.put("/api/models/default", json={"provider": "lmstudio", "model": "lab/alpha"})
            assert response.status_code == 200, response.text
            config = (await client.get("/api/config?refresh=true")).json()
            entry = next(item for item in config["providers"] if item["id"] == "lmstudio")
            assert config["default_provider"] == "lmstudio" and entry["default_model"] == "lab/alpha"
            assert {key: entry["model_profile"][key] for key in ("first_token_timeout", "idle_timeout", "timeout")} == {
                "first_token_timeout": 40, "idle_timeout": 16, "timeout": 110}
    model_requests = [(method, headers) for method, path, headers, _ in requests if path == "/v1/models"]
    assert len(model_requests) == 2
    assert all(method == "GET" and headers["authorization"] == "Bearer private-key" for method, headers in model_requests)
    assert [path for _, path, _, _ in requests if path != "/api/tags"] == ["/api/v0/models", "/v1/models"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("rows,expected", [
    ([{"id": "z-text", "type": "llm"}, {"id": "vision", "type": "vlm"}, {"id": "z-text", "type": "llm"},
      {"id": "text-embedding-local", "type": "embeddings"}, {"id": "laya", "type": "decision"},
      {"id": "custom-text"}, {}, None], ["vision", "z-text"]),
    ([], []),
])
async def test_discovery_uses_valid_v0_model_types_without_falling_back(rows, expected):
    async def respond(writer, request):
        if request[1] == "/api/v0/models":
            await send_json(writer, {"data": rows})
        else:
            await send_json(writer, {"data": [{"id": "should-not-fall-back"}]})

    async with serve(respond) as (address, requests):
        assert await local(address, LMSTUDIO_API_KEY="model-key").discover_models() == expected
    [(method, path, headers, _)] = requests
    assert (method, path, headers["authorization"]) == ("GET", "/api/v0/models", "Bearer model-key")


@pytest.mark.asyncio
@pytest.mark.parametrize("detail,listing,window,num_requests", [
    ({"state": "loaded", "loaded_context_length": 2048}, None, 2048, 1),
    ({"state": "loaded", "loaded_context_length": 32768}, None, 32768, 1),
    ({"state": "loaded", "loaded_context_length": 4096, "max_context_length": 32768}, None, 4096, 1),
    ({"state": "loaded", "loaded_context_length": True, "max_context_length": 32768}, None, 8192, 2),
    ({"id": "other-model", "loaded_context_length": 4096}, {"state": "loaded", "loaded_context_length": 12288}, 12288, 2),
    (None, {"state": "not-loaded", "max_context_length": 16384}, 8192, 2),
    ({"loaded_context_length": 16000, "max_context_length": "16000"}, {"max_context_length": -1}, 8192, 2),
    ({"state": "loaded", "loaded_context_length": 10**400, "max_context_length": 4096}, None, 4096, 2),
    ({"state": "loaded", "loaded_context_length": 32768, "max_context_length": 4096}, None, 4096, 1),
    (None, None, 8192, 2),
])
async def test_context_metadata_preference_and_fallback(detail, listing, window, num_requests):
    # A quarter of the window, between 1,024 and 2,048 tokens.
    output = {2048: 1024, 4096: 1024, 8192: 2048, 12288: 2048, 32768: 2048}[window]
    model = "lab/test-model"
    detail_path = "/api/v0/models/lab%2Ftest-model"

    async def respond(writer, request):
        if request[1] == detail_path and detail is not None:
            await send_json(writer, {"id": model, **detail})
        elif request[1] == "/api/v0/models" and listing is not None:
            await send_json(writer, {"data": [{"id": "other-model", "loaded_context_length": 65536},
                                              {"id": model, **listing}]})
        else:
            await send_json(writer, {}, "404 Not Found")

    async with serve(respond) as (address, requests):
        provider = local(address, LMSTUDIO_MODEL=model, LMSTUDIO_API_KEY="test-key")
        assert provider.context_tokens == 8192 and requests == []  # Construction stays synchronous and offline.
        await provider.prepare()
        await provider.prepare()  # Cache unavailable/invalid metadata too.
        assert (provider.context_tokens, provider.output_tokens, provider.prompt_tokens) == (window, output, window - output)
    assert [(method, path) for method, path, _, _ in requests] == [
        ("GET", path) for path in [detail_path, "/api/v0/models"][:num_requests]]
    assert all(headers["authorization"] == "Bearer test-key" for _, _, headers, _ in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_env,maximum,cold_window", [(None, 262144, 8192), ("4096", 262144, 4096),
                                                         ("8192", 4096, 4096)])
async def test_context_rechecks_cold_model_after_jit_load(monkeypatch, cold_env, maximum, cold_window):
    model = "qwen3.5-4b-neo"
    now, loaded = 0, False
    monkeypatch.setattr("horizon.providers.monotonic", lambda: now)

    async def respond(writer, request):
        nonlocal loaded
        if request[1] == "/v1/chat/completions":
            loaded = True
            await begin(writer)
            await send(writer, delta({"content": "Ready."}, "stop") + DONE)
            return
        assert request[1] == f"/api/v0/models/{model}"
        metadata = {"id": model, "state": "loaded" if loaded else "not-loaded",
                    "max_context_length": 262144 if loaded else maximum}
        if loaded:
            metadata["loaded_context_length"] = 3072
        elif cold_env is not None:
            metadata["loaded_context_length"] = 131072  # Stale metadata must not override the cold budget.
        await send_json(writer, metadata)

    async with serve(respond) as (address, requests):
        env = {"LMSTUDIO_ENDPOINT": address + "/v1"}
        if cold_env is not None:
            env["LMSTUDIO_CONTEXT_TOKENS"] = cold_env
        registry = ProviderRegistry(env)

        async def context():
            provider = registry.resolve("lmstudio", model)
            await provider.prepare()
            return provider.context_tokens, provider.prompt_tokens

        assert await context() == (cold_window, cold_window - max(1024, cold_window // 4))
        reply = await registry.resolve("lmstudio", model).complete(USER)
        assert reply["content"] == "Ready."
        now = 9
        assert await context() == (cold_window, cold_window - max(1024, cold_window // 4))
        assert [method for method, _, _, _ in requests] == ["GET", "POST"]
        now = 10
        assert await context() == (3072, 2048)
        now = 21
        assert await context() == (3072, 2048)
        assert [method for method, _, _, _ in requests] == ["GET", "POST", "GET"]


@pytest.mark.asyncio
async def test_explicit_context_profile_skips_metadata(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "lmstudio", "context_tokens": 4096, "output_tokens": 768}]))

    async def respond(writer, _):
        await send_json(writer, {"id": "test-model", "loaded_context_length": 32768})

    async with serve(respond) as (address, requests):
        provider = local(address, HORIZON_MODEL_PROFILES=str(path), LMSTUDIO_CONTEXT_TOKENS="2048")
        await provider.prepare()
        assert (provider.context_tokens, provider.output_tokens, provider.prompt_tokens) == (4096, 768, 3328)
    assert requests == []


@pytest.mark.asyncio
async def test_context_cache_is_shared_per_model_and_used_by_eval_profile():
    windows = {"first": 4096, "second": 16384}

    async def respond(writer, request):
        model = request[1].rsplit("/", 1)[-1]
        await asyncio.sleep(0.02)  # Let concurrent prepares overlap.
        await send_json(writer, {"id": model, "state": "loaded", "loaded_context_length": windows[model]})

    async with serve(respond) as (address, requests):
        registry = ProviderRegistry({"LMSTUDIO_ENDPOINT": address + "/v1/chat/completions"})
        first, second = (registry.resolve("lmstudio", model) for model in windows)
        _, first_report, _ = await asyncio.gather(first.prepare(), _profile(registry, "lmstudio", "first"), second.prepare())
        assert (first.context_tokens, second.context_tokens) == (4096, 16384)
        assert first_report["context_tokens"] == 4096 and first_report["output_tokens"] == 1024
        second_report = await _profile(registry, "lmstudio", "second")
        assert second_report["context_tokens"] == 16384
    assert sorted(path for _, path, _, _ in requests) == ["/api/v0/models/first", "/api/v0/models/second"]


@pytest.mark.asyncio
async def test_first_runtime_turn_uses_detected_window_and_small_model_profile(tmp_path):
    model = "qwen/qwen3-4b-instruct-2507"
    small = resolve_profile("lmstudio", model)
    assert small.name == "lmstudio-small" and small.instructions == SMALL_MODEL_GUIDANCE
    assert small.temperature == 0.2 and small.tools_allow == SMALL_MODEL_TOOLS
    assert small.keep_alive is None and small.text_tool_calls
    assert small.budgets == {"chat": {"seconds": 900}, "coding": {"seconds": 1800, "model_turns": 50, "tool_calls": 40}}
    assert small.context_tokens is None and small.output_tokens is None
    large = resolve_profile("lmstudio", "qwen/qwen3-32b")
    assert large.name == "lmstudio" and large.text_tool_calls and large.budgets == small.budgets

    async def respond(writer, request):
        if request[0] == "GET":
            await send_json(writer, {"id": model, "state": "loaded", "loaded_context_length": 4096,
                                     "max_context_length": 32768})
        else:
            await begin(writer)
            await send(writer, delta({"content": "Finished."}, "stop") + DONE)

    store = Store(":memory:")
    conversation = store.create_conversation()["id"]
    for i in range(6):
        store.add_message(conversation, "user", f"History marker {i}. " + "u" * 1400)
        store.add_message(conversation, "assistant", "a" * 1400)
    async with serve(respond) as (address, requests):
        registry = ProviderRegistry({"LMSTUDIO_ENDPOINT": address + "/v1", "LMSTUDIO_MODEL": model})
        runtime = Runtime(store, Toolbox(tmp_path), registry, auto_memory=False, post_task_check=False)
        try:
            run = runtime.start(conversation, "Current request", provider_id="lmstudio")
            assert requests == []  # The metadata request belongs to the background run.
            await runtime.tasks[run["id"]]
            finished = store.get_run(run["id"])
            assert finished is not None and finished["status"] == "completed", finished
        finally:
            await runtime.close()
    assert [(method, path) for method, path, _, _ in requests] == [
        ("GET", "/api/v0/models/qwen%2Fqwen3-4b-instruct-2507"), ("POST", "/v1/chat/completions")]
    body = requests[1][3]
    prompt = json.dumps(body["messages"])
    assert len(prompt) <= (4096 - 1024) * 3
    assert SMALL_MODEL_GUIDANCE in prompt and "Current request" in prompt
    assert "History marker 0. " + "u" * 1400 not in prompt
    tools = {item["function"]["name"] for item in body["tools"]}
    assert {"read_file", "list_files"} <= tools <= set(SMALL_MODEL_TOOLS) | {"read_artifact"}
    assert body["temperature"] == 0.2 and body["max_tokens"] == 1024
    assert not ({"keep_alive", "think", "options"} & body.keys())


@pytest.mark.asyncio
async def test_draft_criteria_uses_model_context_before_its_first_request(tmp_path):
    async def respond(writer, request):
        if request[0] == "GET":
            await send_json(writer, {"id": "test-model", "state": "loaded", "loaded_context_length": 1024})
        else:
            await begin(writer)
            await send(writer, delta({"content": '["Draft this."]'}, "stop") + DONE)

    async with serve(respond) as (address, requests):
        runtime = Runtime(Store(":memory:"), Toolbox(tmp_path), local(address))
        result = await runtime.draft_criteria("Draft this. " + "x" * 6000)
    assert result == {"criteria": ["Draft this."], "source": "model"}
    assert [method for method, _, _, _ in requests] == ["GET", "POST"]
    body = requests[1][3]
    assert body["max_tokens"] == 512 and len(json.dumps(body["messages"])) <= 512 * 3


def test_profile_limits_and_default_provider_precedence(tmp_path):
    provider = Provider("lmstudio", env={})
    assert provider.endpoint == "http://127.0.0.1:1234/v1" and provider.model == ""
    assert (provider.timeout, provider.profile.first_token_timeout, provider.profile.idle_timeout) == (900, 600, 60)
    assert Provider(env={"LMSTUDIO_MODEL": "local"}).provider_id == "ollama"
    assert Provider(env={"HORIZON_PROVIDER": "lmstudio"}).provider_id == "lmstudio"
    with pytest.raises(ProviderError, match="Select an LM Studio model"):
        asyncio.run(provider.complete(USER))

    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "lmstudio", "model": "local", "timeout": 49, "first_token_timeout": 37,
                                 "context_tokens": 4096, "output_tokens": 1000}]))
    env = {"LMSTUDIO_MODEL": "local", "LMSTUDIO_TIMEOUT": "200", "LMSTUDIO_FIRST_TOKEN_TIMEOUT": "120",
           "LMSTUDIO_IDLE_TIMEOUT": "11", "OPENAI_CONTEXT_TOKENS": "999", "HORIZON_MODEL_PROFILES": str(path)}
    provider = Provider("lmstudio", env=env, timeout=48)
    assert (provider.timeout, provider.profile.first_token_timeout, provider.profile.idle_timeout) == (48, 37, 11)
    assert provider.prompt_tokens == 3096 and provider.output_tokens == 1000
    other = Provider("lmstudio", env=env, model="other")
    assert (other.timeout, other.profile.first_token_timeout, other.profile.idle_timeout) == (200, 120, 11)
    assert (other.context_tokens, other.output_tokens, other.prompt_tokens) == (8192, 2048, 6144)


@pytest.mark.parametrize(("entry", "name"), [
    ({"first_token_timeout": 0}, "first_token_timeout"), ({"first_token_timeout": True}, "first_token_timeout"),
    ({"first_token_timeout": 3, "timeout": 2}, "first_token_timeout"), ({"idle_timeout": 0}, "idle_timeout"),
])
def test_invalid_model_profile(tmp_path, entry, name):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "lmstudio", **entry}]))
    with pytest.raises(ValueError, match=name):
        resolve_profile("lmstudio", "model", {"HORIZON_MODEL_PROFILES": str(path)})


@pytest.mark.parametrize(("key", "value"), [
    ("LMSTUDIO_TTL", "0"), ("LMSTUDIO_TTL", "-1"), ("LMSTUDIO_TTL", "5m"), ("LMSTUDIO_TIMEOUT", "not an integer"),
    ("LMSTUDIO_FIRST_TOKEN_TIMEOUT", "0.5"), ("LMSTUDIO_IDLE_TIMEOUT", "0"),
    ("LMSTUDIO_CONTEXT_TOKENS", "1"), ("LMSTUDIO_CONTEXT_TOKENS", "auto"),
])
def test_invalid_environment(key, value):
    with pytest.raises(ValueError, match=key):
        Provider("lmstudio", env={key: value})
