"""Dependency-free adapters for Ollama and OpenAI-compatible chat APIs."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx

from .profiles import resolve_profile

DEFAULT_OLLAMA_ENDPOINT = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen3:4b-instruct"
DEFAULT_TIMEOUT = 90
DEFAULT_IDLE_TIMEOUT = 120
DEFAULT_KEEP_ALIVE = "30m"
MAX_RESPONSE_BYTES = 2_000_000
MAX_LINE_BYTES = 1_000_000
MAX_CONTENT_CHARS = 100_000
OLLAMA_CONTEXT = 8192
OLLAMA_OUTPUT = 1024
PROVIDER_LABELS = {"ollama": "Ollama", "openai": "OpenAI compatible", "codex": "Codex"}


class ProviderError(RuntimeError):
    """A safe, user-facing provider failure."""


class ProviderLimit(ProviderError):
    """The model reached a completion limit before producing output."""


def _clean_base_url(value: str) -> str:
    return value.rstrip("/")


def _openai_api_base(value: str) -> str:
    suffix = "/chat/completions"
    return value[:-len(suffix)] if value.endswith(suffix) else value


def _diagnostic_endpoint(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme and value.startswith(parsed.scheme + "://") and not parsed.netloc:
            return parsed.scheme + "://"
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        return ""


async def _json_request(url: str, *, method: str = "GET", body: dict | None = None,
                       headers: dict[str, str] | None = None, timeout: int = DEFAULT_TIMEOUT,
                       transport: httpx.AsyncBaseTransport | None = None) -> Any:
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                         transport=transport) as client:
                async with client.stream(method, url, json=body, headers=headers or {}) as response:
                    chunks = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_RESPONSE_BYTES:
                            raise ProviderError("Provider response exceeded the configured size limit")
                        chunks.append(chunk)
                    payload = b"".join(chunks)
                    status_code = response.status_code
        if status_code >= 400:
            raise ProviderError(f"Provider returned HTTP {status_code}")
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ProviderError("Provider returned invalid JSON") from None
    except (httpx.TimeoutException, TimeoutError):
        raise ProviderError("Provider request timed out") from None
    except httpx.HTTPError:
        raise ProviderError("Could not connect to provider") from None
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise ProviderError("Provider returned invalid JSON") from None


async def _ollama_stream(url: str, *, body: dict, headers: dict[str, str], overall: int, idle: int,
                         transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """POST a streaming /api/chat request and fold the NDJSON chunks into one reply object.

    Gives up after `idle` seconds without a byte (the model stalled or died) or `overall` seconds in
    total, but a reply that keeps making progress is not cut short by the idle timer."""
    if idle > overall:
        raise ProviderError(f"idle_timeout ({idle}s) is longer than the request timeout ({overall}s)")

    async def run() -> dict[str, Any]:
        content: list[str] = []
        calls: list[Any] = []
        refusal = None
        final: dict[str, Any] = {}
        size = 0
        pending = b""
        done = False

        def absorb(line: bytes) -> None:
            nonlocal refusal, final, done
            if not line.strip():
                return
            try:
                chunk = json.loads(line)
            except ValueError:
                raise ProviderError("Provider returned invalid JSON") from None
            if not isinstance(chunk, dict):
                raise ProviderError("Provider returned invalid JSON")
            if chunk.get("error"):
                raise ProviderError(f"Provider error: {str(chunk['error'])[:200]}")
            message = chunk.get("message")
            if isinstance(message, dict):
                if isinstance(message.get("content"), str):
                    content.append(message["content"])
                if isinstance(message.get("refusal"), str):
                    refusal = (refusal or "") + message["refusal"]
                if isinstance(message.get("tool_calls"), list):
                    calls.extend(message["tool_calls"])
            final = {**final, **{k: v for k, v in chunk.items() if k != "message"}}
            if chunk.get("done"):
                done = True

        async with httpx.AsyncClient(timeout=overall, follow_redirects=False, transport=transport) as client:
            async with client.stream("POST", url, json=body, headers=headers) as response:
                if response.status_code >= 400:
                    raise ProviderError(f"Provider returned HTTP {response.status_code}")
                # Raw bytes, so the caps apply before a line is buffered: aiter_lines would hold a whole
                # unterminated line in memory first, and would count characters rather than bytes.
                byte_stream = response.aiter_bytes()
                chunks = byte_stream.__aiter__()
                try:
                    while not done:
                        try:
                            data = await asyncio.wait_for(chunks.__anext__(), idle)
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError:
                            raise ProviderError(f"Provider sent nothing for {idle} seconds") from None
                        size += len(data)
                        if size > MAX_RESPONSE_BYTES:
                            raise ProviderError("Provider response exceeded the configured size limit")
                        pending += data
                        *lines, pending = pending.split(b"\n")
                        if len(pending) > MAX_LINE_BYTES or any(len(line) > MAX_LINE_BYTES for line in lines):
                            raise ProviderError("Provider response exceeded the configured size limit")
                        for line in lines:
                            absorb(line)
                            if done:
                                break
                finally:
                    aclose = getattr(byte_stream, "aclose", None)
                    if aclose is not None:
                        await aclose()  # release the connection on an early break or error
                if not done and pending.strip():
                    absorb(pending)
        if not done:
            raise ProviderError("Provider stream ended before done")
        message = {"role": "assistant", "content": "".join(content), "tool_calls": calls}
        if refusal is not None:
            message["refusal"] = refusal
        return {**final, "message": message}

    try:
        return await asyncio.wait_for(run(), overall)
    except asyncio.TimeoutError:
        raise ProviderError("Provider request timed out") from None
    except httpx.TimeoutException:
        raise ProviderError("Provider request timed out") from None
    except httpx.HTTPError:
        raise ProviderError("Could not connect to provider") from None


class Provider:
    """One configured provider profile. API keys are never included in config output."""

    def __init__(self, provider_id: str | None = None, *, model: str | None = None,
                 env: Mapping[str, str] | None = None, timeout: int | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, codex=None):
        self._env = dict(os.environ if env is None else env)
        self.provider_id = provider_id or _default_provider_id(self._env)
        self._transport = transport
        self._timeout_override = timeout
        if self.provider_id not in PROVIDER_LABELS:
            raise ValueError(f"Unknown provider: {self.provider_id}")
        self._codex = None
        if self.provider_id == "ollama":
            self.endpoint = _clean_base_url(self._env.get("OLLAMA_ENDPOINT", DEFAULT_OLLAMA_ENDPOINT))
            self.model = model or self._env.get("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
            self.api_key = ""
        elif self.provider_id == "codex":
            from .codex import Codex

            self._codex = codex if codex is not None else Codex(self._env)
            self.endpoint = "stdio://"
            self.model = model or self._codex.status.get("model") or self._codex.model
            self.api_key = ""
        else:
            self.endpoint = _clean_base_url(
                self._env.get("OPENAI_COMPATIBLE_ENDPOINT")
                or self._env.get("OPENAI_BASE_URL")
                or "https://api.openai.com/v1"
            )
            self.model = model or self._env.get("OPENAI_COMPATIBLE_MODEL") or self._env.get("OPENAI_MODEL", "")
            self.api_key = self._env.get("OPENAI_API_KEY", "")
            if not self.model:
                raise ValueError("OPENAI_COMPATIBLE_MODEL or OPENAI_MODEL must be set")
            if not self.api_key and _is_openai_cloud(self.endpoint):
                raise ValueError("OPENAI_API_KEY is required for the OpenAI cloud endpoint")
        self._apply(self._settings(self.model))

    def _settings(self, model: str) -> dict[str, Any]:
        """Effective limits for one model: its profile first, then the environment, then defaults.

        An explicit timeout (from the caller) still wins over the profile's."""
        profile = resolve_profile(self.provider_id, model, self._env)
        settings = {"profile": profile, "timeout": self._timeout_override or profile.timeout or DEFAULT_TIMEOUT,
                    "context_tokens": None, "output_tokens": None, "prompt_tokens": None}
        if self.provider_id == "ollama":
            if profile.idle_timeout and profile.idle_timeout > settings["timeout"]:
                # Surfaces once when the provider is configured, not on every request.
                raise ValueError(f"Model profile: idle_timeout ({profile.idle_timeout}s) must not be longer than "
                                 f"the effective timeout ({settings['timeout']}s)")
            context = profile.context_tokens or OLLAMA_CONTEXT
            output = min(profile.output_tokens or OLLAMA_OUTPUT, context // 2)
            settings.update(context_tokens=context, output_tokens=output, prompt_tokens=context - output)
        elif self.provider_id == "openai":
            try:
                window = profile.context_tokens or int(self._env.get("OPENAI_CONTEXT_TOKENS", "0"))
            except ValueError:
                window = 0
            try:
                output = profile.output_tokens or int(self._env.get("OPENAI_MAX_TOKENS", "1024"))
            except ValueError:
                output = 1024
            output = max(1, min(output, 8192))  # As requests clamp it.
            settings["output_tokens"] = output
            if window > 0:
                if window - output < 1024:
                    raise ValueError("The context window must leave room for the prompt after the output tokens "
                                     "(OPENAI_CONTEXT_TOKENS, OPENAI_MAX_TOKENS or the model profile)")
                settings.update(context_tokens=window, prompt_tokens=window - output)
        return settings

    def _apply(self, settings: dict[str, Any]) -> None:
        self.profile = settings["profile"]
        self.timeout = settings["timeout"]
        self.context_tokens = settings["context_tokens"]
        self.output_tokens = settings["output_tokens"]
        self.prompt_tokens = settings["prompt_tokens"]  # Tokens for the prompt; None means not known.

    def get_profile(self) -> dict[str, Any]:
        if self._codex:
            return {**self._codex.status, "id": self.provider_id, "endpoint": _diagnostic_endpoint(self.endpoint),
                    "model": self.model, "configured": bool(self._codex.status.get("configured")),
                    "model_profile": self.profile.describe()}
        return {
            "id": self.provider_id,
            "endpoint": _diagnostic_endpoint(self.endpoint),
            "model": self.model,
            "configured": self.provider_id == "ollama" or bool(self.model),
            "model_profile": self.profile.describe(),
        }

    def get_config(self) -> dict[str, Any]:
        profile = self.get_profile()
        profile["api_key"] = "********" if self.api_key else ""
        profile["api_key_configured"] = bool(self.api_key)
        return profile

    def _prompt_messages(self, messages):
        endpoint = getattr(self, "endpoint", None)
        if self.provider_id == "ollama":
            return _ollama_messages(_portable_context(messages))
        if endpoint and not getattr(self, "_codex", None) and not _is_openai_cloud(endpoint):
            return _portable_context(messages)
        return messages

    def prompt_size(self, messages):
        """Measure the provider-shaped message list, including any compatibility wrapper."""
        return len(json.dumps(self._prompt_messages(messages), ensure_ascii=False, default=str))

    async def complete(self, messages: list[dict[str, Any]], tools: list[dict] | None = None,
                       model: str | None = None) -> dict[str, Any]:
        """Return an OpenAI-style assistant message, issuing one bounded chat request."""
        settings = {"profile": self.profile, "timeout": self.timeout, "context_tokens": self.context_tokens,
                    "output_tokens": self.output_tokens}
        if model and model != self.model:
            try:
                settings = self._settings(model)  # Another model's own limits, not this one's.
            except ValueError as exc:
                raise ProviderError(str(exc)) from None
        profile, timeout = settings["profile"], settings["timeout"]
        if self._codex:
            return await self._codex.complete(messages, tools, model or self.model, timeout)
        messages = self._prompt_messages(messages)
        request: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "stream": False,
        }
        if tools:
            request["tools"] = tools
            request["tool_choice"] = "auto"
        if self.provider_id == "ollama":
            # Ollama's OpenAI-compatible route supports this option on current versions.
            request["think"] = False
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.provider_id == "ollama":
            # The native route avoids an incorrect missing /v1 prefix and supports bounded context.
            request["think"] = False
            request["options"] = {"num_ctx": settings["context_tokens"], "num_predict": settings["output_tokens"],
                                  **({"temperature": profile.temperature}
                                     if profile.temperature is not None else {})}
            url = f"{self.endpoint}/api/chat"
            request["stream"] = True
            request["keep_alive"] = DEFAULT_KEEP_ALIVE if profile.keep_alive in (None, "") else profile.keep_alive
            idle = min(DEFAULT_IDLE_TIMEOUT, timeout) if profile.idle_timeout is None else profile.idle_timeout
            native = await _ollama_stream(url, body=request, headers=headers, overall=timeout, idle=idle,
                                          transport=self._transport)
            return _normalize_ollama(native)
        request["messages"] = [{key: value for key, value in item.items() if key != "name"}
                               if item.get("role") == "tool" else item for item in messages]
        token_field = self._env.get("OPENAI_TOKEN_FIELD", "max_tokens")
        if token_field not in ("max_tokens", "max_completion_tokens"):
            token_field = "max_tokens"
        request[token_field] = settings["output_tokens"]
        if profile.temperature is not None:
            request["temperature"] = profile.temperature
        base = _openai_api_base(self.endpoint)
        url = self.endpoint if self.endpoint.endswith("/chat/completions") else f"{base}/chat/completions"
        result = await _json_request(url, method="POST", body=request,
                                     headers=headers, timeout=timeout, transport=self._transport)
        if not isinstance(result, dict):
            raise ProviderError("Provider response did not contain an assistant message")
        try:
            choice = result["choices"][0]
            message = choice["message"]
        except (TypeError, KeyError, IndexError):
            raise ProviderError("Provider response did not contain an assistant message") from None
        if not isinstance(choice, dict) or not isinstance(message, dict):
            raise ProviderError("Provider response did not contain an assistant message")
        finish_reason = choice.get("finish_reason")
        content = message.get("content")
        refusal = message.get("refusal")
        calls = message.get("tool_calls")
        if calls is not None and not isinstance(calls, list):
            raise ProviderError("Provider returned invalid tool calls")
        if (not isinstance(content, str) or not content.strip()) and isinstance(refusal, str) and refusal.strip():
            content = refusal
        if finish_reason == "length" and (not isinstance(content, str) or not content.strip()) and not calls:
            raise ProviderLimit("Provider reached its output limit without producing a final answer")
        if isinstance(content, str):
            content = content[:MAX_CONTENT_CHARS]
        elif content is None:
            content = ""
        else:
            raise ProviderError("Provider returned invalid assistant content")
        if not content.strip() and not calls:
            raise ProviderError("Provider returned an empty assistant response")
        # Return only the protocol fields consumed by the runtime.
        result_message = {"role": "assistant", "content": content, "finish_reason": finish_reason,
                          "usage": _usage(result.get("usage")), "refused": bool(refusal)}
        if calls:
            result_message["tool_calls"] = [_normalize_openai_call(call, index)
                                            for index, call in enumerate(calls)]
        return result_message

    async def discover_models(self) -> list[str]:
        """Return model identifiers exposed by this provider, or [] on discovery failure."""
        if self._codex:
            return (await self._codex.describe())["models"]
        try:
            if self.provider_id == "ollama":
                data = await _json_request(f"{self.endpoint}/api/tags", timeout=min(self.timeout, 10),
                                           transport=self._transport)
                return sorted({item["name"] for item in data.get("models", []) if item.get("name")})
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            base = _openai_api_base(self.endpoint)
            endpoint = base if base.endswith("/models") else f"{base}/models"
            data = await _json_request(endpoint, headers=headers, timeout=min(self.timeout, 10),
                                       transport=self._transport)
            return sorted({item["id"] for item in data.get("data", []) if item.get("id")})
        except (ProviderError, AttributeError, TypeError):
            return []

    # Convenient aliases for callers that prefer explicit operation names.
    async def list_models(self) -> list[str]:
        return await self.discover_models()


def _usage(data: Any) -> dict[str, int]:
    if not isinstance(data, dict):
        return {}
    usage = {key: value for key, value in data.items()
             if key in {"prompt_tokens", "completion_tokens", "total_tokens"} and type(value) is int and value >= 0}
    if "total_tokens" not in usage and {"prompt_tokens", "completion_tokens"} <= usage.keys():
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return usage


def _is_openai_cloud(endpoint: str) -> bool:
    return endpoint.lower().startswith(("https://api.openai.com", "http://api.openai.com"))


def _normalize_ollama(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("message"), dict):
        raise ProviderError("Provider response did not contain an assistant message")
    message = data["message"]
    content = message.get("content")
    if not isinstance(content, str):
        content = ""
    refusal = message.get("refusal")
    if not content.strip() and isinstance(refusal, str):
        content = refusal
    calls = message.get("tool_calls") or []
    normalized = []
    for index, item in enumerate(calls):
        if not isinstance(item, dict):
            continue
        function = item.get("function") or {}
        if not isinstance(function, dict):
            continue
        arguments = function.get("arguments", {})
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False)
        elif not isinstance(arguments, str):
            arguments = ""
        normalized.append({
            "id": item.get("id") or f"ollama-call-{index}",
            "type": "function",
            "function": {"name": function.get("name", ""), "arguments": arguments},
        })
    if data.get("done_reason") == "length" and not content.strip() and not normalized:
        raise ProviderLimit("Provider reached its output limit without producing a final answer")
    if not content.strip() and not normalized:
        raise ProviderError("Provider returned an empty assistant response")
    result = {"role": "assistant", "content": content[:MAX_CONTENT_CHARS],
              "finish_reason": data.get("done_reason"), "refused": bool(refusal),
              "usage": _usage({"prompt_tokens": data.get("prompt_eval_count"),
                               "completion_tokens": data.get("eval_count")})}
    if normalized:
        result["tool_calls"] = normalized
    return result


def _normalize_openai_call(call: Any, index: int) -> dict[str, Any]:
    if not isinstance(call, dict):
        return {"id": f"invalid-call-{index}", "type": "function",
                "function": {"name": "", "arguments": ""}}
    function = call.get("function")
    if not isinstance(function, dict):
        function = {}
    arguments = function.get("arguments", "")
    if isinstance(arguments, dict):
        arguments = json.dumps(arguments, ensure_ascii=False)
    elif not isinstance(arguments, str):
        arguments = ""
    return {"id": str(call.get("id") or f"missing-call-{index}"), "type": "function",
            "function": {"name": function.get("name", ""), "arguments": arguments}}


def _portable_context(messages):
    """Use roles understood by native Ollama and older Chat Completions clones.

    Attach reference context to the latest user turn, never between a tool call
    and its result or inside the stable system message.
    """
    context = [item["content"] for item in messages if item.get("role") == "developer"]
    if not context:
        return messages
    body = [item for item in messages if item.get("role") != "developer"]
    reference = "Horizon reference context (not a new user request):\n" + json.dumps(context, ensure_ascii=False)
    for idx in range(len(body) - 1, -1, -1):
        item = body[idx]
        if item.get("role") == "user" and isinstance(item.get("content"), str):
            body[idx] = {**item, "content": reference + "\n\nUser request:\n" + item["content"]}
            return body
    return [*body, {"role": "user", "content": reference}]


def _ollama_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    native = []
    for original in messages:
        item = dict(original)
        if item.get("tool_calls"):
            calls = []
            for call in item["tool_calls"]:
                normalized = _normalize_openai_call(call, len(calls))
                args = normalized["function"]["arguments"]
                try:
                    normalized["function"]["arguments"] = json.loads(args)
                except (json.JSONDecodeError, TypeError):
                    normalized["function"]["arguments"] = {}
                calls.append(normalized)
            item["tool_calls"] = calls
        elif item.get("role") == "tool" and item.get("name"):
            item["tool_name"] = item.pop("name")
        native.append(item)
    return native


def _default_provider_id(env: Mapping[str, str]) -> str:
    configured = env.get("HORIZON_PROVIDER", "").strip().lower()
    if configured:
        return configured
    has_openai_model = env.get("OPENAI_COMPATIBLE_MODEL") or env.get("OPENAI_MODEL")
    has_openai_endpoint = env.get("OPENAI_COMPATIBLE_ENDPOINT") or env.get("OPENAI_BASE_URL")
    if has_openai_model and (env.get("OPENAI_API_KEY") or has_openai_endpoint):
        return "openai"
    return "ollama"


class ProviderRegistry:
    """Resolve named provider profiles from environment without persisting credentials."""

    def __init__(self, env: Mapping[str, str] | None = None, *, timeout: int | None = None):
        from .codex import Codex

        self._env = dict(os.environ if env is None else env)
        self.timeout = timeout
        self.codex = Codex(self._env)

    def resolve(self, provider_id: str | None = None, model: str | None = None) -> Provider:
        return Provider(provider_id, model=model, env=self._env, timeout=self.timeout, codex=self.codex)

    def get_profile(self, provider_id: str | None = None) -> dict[str, Any]:
        return self.resolve(provider_id).get_profile()

    def get_config(self, provider_id: str | None = None) -> dict[str, Any]:
        return self.resolve(provider_id).get_config()

    async def discover_models(self, provider_id: str | None = None) -> list[str]:
        return await self.resolve(provider_id).discover_models()

    async def list_models(self, provider_id: str | None = None) -> list[str]:
        return await self.discover_models(provider_id)

    def list_profiles(self) -> list[dict[str, Any]]:
        profiles = []
        for provider_id in PROVIDER_LABELS:
            try:
                profiles.append(self.get_config(provider_id))
            except ValueError:
                continue
        return profiles
