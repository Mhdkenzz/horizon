"""Adapters for Ollama, LM Studio, and OpenAI-compatible chat APIs."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections import OrderedDict
from dataclasses import replace
from time import monotonic
from typing import Any, Awaitable, Callable, Iterator, Mapping
from urllib.parse import quote, urlsplit, urlunsplit
from weakref import WeakValueDictionary

import httpx

from .common import is_status
from .profiles import LOCAL_OUTPUT_TOKENS, ModelProfile, resolve_profile

DEFAULT_OLLAMA_ENDPOINT = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen3:4b-instruct"
DEFAULT_LMSTUDIO_ENDPOINT = "http://127.0.0.1:1234/v1"
DEFAULT_LMSTUDIO_TIMEOUT = 900
DEFAULT_LMSTUDIO_FIRST_TOKEN_TIMEOUT = 600
DEFAULT_LMSTUDIO_IDLE_TIMEOUT = 60
DEFAULT_LMSTUDIO_CONTEXT = 8192
SMALL_OUTPUT = 1024  # What is asked for when a server of unknown size refuses the usual answer length.
LMSTUDIO_OUTPUT = 1024  # At least this much, up to LOCAL_OUTPUT_TOKENS in a larger window.
LMSTUDIO_METADATA_TIMEOUT = 2
DEFAULT_TIMEOUT = 90
DEFAULT_KEEP_ALIVE = "30m"
MAX_RESPONSE_BYTES = 2_000_000
MAX_LINE_BYTES = 1_000_000
MAX_CONTENT_CHARS = 100_000
OLLAMA_CONTEXT = 8192
OLLAMA_OUTPUT = 1024
PROVIDER_LABELS = {"ollama": "Ollama", "openai": "OpenAI compatible", "lmstudio": "LM Studio", "codex": "Codex"}


class ProviderError(RuntimeError):
    """A safe, user-facing provider failure."""

    status: int | None = None  # The HTTP status, when the provider answered with one.


class ProviderUnavailable(ProviderError):
    """A failure that asking again may well fix: a dropped connection, a busy or restarting server.

    ``retries`` caps how often one request is repeated; a request that timed out was already given its full wait."""

    def __init__(self, message: str, *, retries: int = 5):
        super().__init__(message)
        self.retries = retries


class ProviderAllowance(ProviderError):
    """The account's usage limit is reached, so asking again helps only after it resets."""


class ProviderLimit(ProviderError):
    """The model reached a completion limit before producing output."""


def _http_error(status: int) -> ProviderError:
    message = f"Provider returned HTTP {status}"
    error = ProviderUnavailable(message) if status in (408, 425, 429) or status >= 500 else ProviderError(message)
    error.status = status
    return error


def _clean_base_url(value: str) -> str:
    return value.rstrip("/")


def _openai_api_base(value: str) -> str:
    suffix = "/chat/completions"
    return value[:-len(suffix)] if value.endswith(suffix) else value


def _lmstudio_metadata_url(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    path = _openai_api_base(parsed.path).removesuffix("/v1")
    return urlunsplit((parsed.scheme, parsed.netloc, f"{path}/api/v0/models", "", ""))


def _model_rows(payload: Any) -> list[dict] | None:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip()]


_EMBEDDING_ID = re.compile(r"(?<![a-z0-9])embed(?:dings?|der)?(?![a-z0-9])", re.IGNORECASE)


def _lmstudio_chat_model(row: dict, *, typed: bool) -> bool:
    kind = row.get("type")
    if isinstance(kind, str) and kind.strip():
        return kind.strip().lower() in ("llm", "vlm")
    return not typed and not _EMBEDDING_ID.search(row["id"])


def _lmstudio_context_size(value: Any) -> int | None:
    # Leave room for prompt/output and reject sizes that can't be safely budgeted.
    return value if type(value) is int and 2 <= value <= sys.maxsize else None


def _lmstudio_context(row: dict, fallback: int) -> tuple[int, bool]:
    loaded = _lmstudio_context_size(row.get("loaded_context_length")) if row.get("state") == "loaded" else None
    window = loaded or fallback
    maximum = _lmstudio_context_size(row.get("max_context_length"))
    if maximum is not None:
        window = min(window, maximum)
    return window, loaded is not None


def _lmstudio_cold_context(env: Mapping[str, str]) -> int:
    raw = env.get("LMSTUDIO_CONTEXT_TOKENS", "").strip()
    if not raw:
        return DEFAULT_LMSTUDIO_CONTEXT
    try:
        value = _lmstudio_context_size(int(raw)) if raw.isascii() and raw.isdecimal() else None
        if value is not None:
            return value
    except ValueError:
        pass
    raise ValueError("LMSTUDIO_CONTEXT_TOKENS must be an integer window of at least 2 tokens")


class _LMStudioContexts:
    """Cache per registry/model, coalescing concurrent lookups without blocking other model IDs."""

    def __init__(self):
        self._values: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def get(self, model: str, fetch: Callable[[], Awaitable[tuple[int, bool]]]) -> int:
        async with self._locks.setdefault(model, asyncio.Lock()):
            cached = self._values.get(model)
            if cached is not None and monotonic() < cached[0]:
                self._values.move_to_end(model)
                return cached[1]
            window, confirmed_loaded = await fetch()
            # Recheck cold and unknown contexts sooner so the next turn can see a JIT load.
            self._values[model] = (monotonic() + (60 if confirmed_loaded else 10), window)
            self._values.move_to_end(model)
            if len(self._values) > 256:
                self._values.popitem(last=False)
            return window


def _diagnostic_endpoint(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme and value.startswith(parsed.scheme + "://") and not parsed.netloc:
            return parsed.scheme + "://"
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        return ""


def _positive_seconds(env: Mapping[str, str], key: str, default: int | None = None) -> int | None:
    value = env.get(key, "").strip()
    if not value:
        return default
    try:
        seconds = int(value)
        if value.isascii() and value.isdecimal() and seconds > 0:
            return seconds
    except ValueError:
        pass
    raise ValueError(f"{key} must be a positive integer number of seconds")


def _codex_env(env: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in env.items() if key != "LMSTUDIO_API_KEY"}


async def _json_request(url: str, *, method: str = "GET", body: dict | None = None,
                       headers: dict[str, str] | None = None, timeout: int = DEFAULT_TIMEOUT,
                       transport: httpx.AsyncBaseTransport | None = None, trust_env: bool = True) -> Any:
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                         transport=transport, trust_env=trust_env) as client:
                async with client.stream(method, url, json=body, headers=headers or {}) as response:
                    if response.status_code >= 400:
                        raise _http_error(response.status_code)
                    chunks = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_RESPONSE_BYTES:
                            raise ProviderError("Provider response exceeded the configured size limit")
                        chunks.append(chunk)
                    payload = b"".join(chunks)
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ProviderUnavailable("Provider returned invalid JSON", retries=2) from None
    except (httpx.TimeoutException, TimeoutError):
        raise ProviderUnavailable("Provider request timed out", retries=1) from None
    except httpx.HTTPError:
        raise ProviderUnavailable("Could not connect to provider") from None
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise ProviderUnavailable("Provider returned invalid JSON", retries=2) from None


async def _ollama_stream(url: str, *, body: dict, headers: dict[str, str], overall: int, idle: int,
                         transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """POST a streaming /api/chat request and fold the NDJSON chunks into one reply object.

    Gives up after `idle` seconds without a byte, counted from the start of the response, or `overall`
    seconds in total, but a reply that keeps making progress is not cut short by the idle timer."""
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
                raise ProviderUnavailable("Provider returned invalid JSON", retries=2) from None
            if not isinstance(chunk, dict):
                raise ProviderUnavailable("Provider returned invalid JSON", retries=2)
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
                    raise _http_error(response.status_code)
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
                            raise ProviderUnavailable(f"Provider sent nothing for {idle} seconds", retries=1) from None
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
            raise ProviderUnavailable("Provider stream ended before done")
        message = {"role": "assistant", "content": "".join(content), "tool_calls": calls}
        if refusal is not None:
            message["refusal"] = refusal
        return {**final, "message": message}

    try:
        return await asyncio.wait_for(run(), overall)
    except asyncio.TimeoutError:
        raise ProviderUnavailable("Provider request timed out", retries=1) from None
    except httpx.TimeoutException:
        raise ProviderUnavailable("Provider request timed out", retries=1) from None
    except httpx.HTTPError:
        raise ProviderUnavailable("Could not connect to provider") from None


_SSE_NEWLINE = re.compile(br"\r\n?|\n")
_SSE_HEARTBEAT_TYPES = {b"ping", b"heartbeat", b"keepalive", b"keep-alive"}


class _SSEFrames:
    """Split a byte stream into bounded SSE events, independent of transport chunking."""

    def __init__(self):
        self.size = 0
        self.line = bytearray()
        self.data: list[bytes] = []
        self.event = b""
        self.first_line = True
        self.skip_lf = False

    def feed(self, chunk: bytes) -> Iterator[tuple[bytes, bytes]]:
        self.size += len(chunk)
        if self.size > MAX_RESPONSE_BYTES:
            raise ProviderError("Provider response exceeded the configured size limit")
        if not chunk:
            return
        pos = int(self.skip_lf and chunk.startswith(b"\n"))
        self.skip_lf = chunk.endswith(b"\r")
        for match in _SSE_NEWLINE.finditer(chunk, pos):
            self._append(chunk[pos:match.start()])
            pos = match.end()
            line = bytes(self.line)
            self.line.clear()
            if self.first_line:
                self.first_line = False
                line = line.removeprefix(b"\xef\xbb\xbf")
            if not line:
                data, event = self.data, self.event
                self.data, self.event = [], b""
                if data:
                    yield event, b"\n".join(data)
            else:
                name, _, value = line.partition(b":")
                if name == b"data":
                    self.data.append(value.removeprefix(b" "))
                elif name == b"event":
                    self.event = value.removeprefix(b" ")
        self._append(chunk[pos:])

    def _append(self, value: bytes) -> None:
        if len(self.line) + len(value) > MAX_LINE_BYTES:
            raise ProviderError("Provider response exceeded the configured size limit")
        self.line.extend(value)


async def _lmstudio_stream(url: str, *, body: dict, headers: dict[str, str], overall: int,
                           first_token: int, idle: int,
                           transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    content: list[str] = []
    refusal: list[str] = []
    calls: dict[int, dict[str, list[str]]] = {}
    usage: dict[str, Any] = {}
    finish_reason = None
    generated = False

    def absorb(payload: bytes) -> bool:
        nonlocal finish_reason
        try:
            packet = json.loads(payload)
        except (ValueError, RecursionError):
            raise ProviderError("LM Studio returned invalid SSE JSON") from None
        if not isinstance(packet, dict):
            raise ProviderError("LM Studio returned invalid SSE JSON")
        if packet.get("error"):
            raise ProviderUnavailable("LM Studio returned an error in the chat stream", retries=2)
        if isinstance(packet.get("usage"), dict):
            usage.update(packet["usage"])
        choices = packet.get("choices") or []
        if not isinstance(choices, list):
            raise ProviderError("LM Studio returned invalid SSE choices")
        progress = False
        for choice in choices:
            if not isinstance(choice, dict):
                raise ProviderError("LM Studio returned invalid SSE choices")
            if choice.get("index", 0) != 0:
                continue
            if isinstance(choice.get("finish_reason"), str):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                raise ProviderError("LM Studio returned an invalid SSE delta")
            for field, fragments in (("content", content), ("refusal", refusal),
                                     ("reasoning_content", None), ("reasoning", None)):
                fragment = delta.get(field)
                if isinstance(fragment, str) and fragment:
                    progress = True
                    if fragments is not None:
                        fragments.append(fragment)
            tool_deltas = delta.get("tool_calls")
            if tool_deltas is None:
                continue
            if not isinstance(tool_deltas, list):
                raise ProviderError("LM Studio returned invalid tool-call deltas")
            for pos, call in enumerate(tool_deltas):
                idx = call.get("index", pos) if isinstance(call, dict) else None
                if type(idx) is not int or idx < 0:
                    raise ProviderError("LM Studio returned an invalid tool-call index")
                function = call.get("function") or {}
                if not isinstance(function, dict) or call.get("type") not in (None, "function"):
                    raise ProviderError("LM Studio returned an invalid function delta")
                for field, fragment in (("id", call.get("id")), ("name", function.get("name")),
                                        ("arguments", function.get("arguments"))):
                    if fragment is None or fragment == "":
                        continue
                    if not isinstance(fragment, str):
                        raise ProviderError("LM Studio returned an invalid function delta")
                    calls.setdefault(idx, {}).setdefault(field, []).append(fragment)
                    progress = True
        return progress

    async def stream(phase: asyncio.Timeout) -> dict[str, Any]:
        nonlocal generated
        loop = asyncio.get_running_loop()
        async with httpx.AsyncClient(timeout=None, follow_redirects=False, transport=transport,
                                     trust_env=False) as client:
            async with client.stream("POST", url, json=body, headers=headers) as response:
                if not response.is_success:
                    raise _http_error(response.status_code)
                if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
                    raise ProviderError("LM Studio did not return an SSE chat stream")
                frames = _SSEFrames()
                async for chunk in response.aiter_bytes():
                    for kind, payload in frames.feed(chunk):
                        if kind in _SSE_HEARTBEAT_TYPES or not payload.strip():
                            continue
                        if kind == b"error":
                            raise ProviderUnavailable("LM Studio returned an error in the chat stream", retries=2)
                        if payload.strip() == b"[DONE]":
                            tools = []
                            for _, fields in sorted(calls.items()):
                                name = "".join(fields.get("name", []))
                                if not name:
                                    raise ProviderError("LM Studio returned a tool call without a function name")
                                tools.append({"id": "".join(fields.get("id", [])), "function": {
                                    "name": name, "arguments": "".join(fields.get("arguments", []))}})
                            return {"choices": [{"message": {"content": "".join(content), "refusal": "".join(refusal),
                                                             "tool_calls": tools}, "finish_reason": finish_reason}],
                                    "usage": usage}
                        if absorb(payload):
                            # Only generation replaces the request-start deadline with a rolling idle deadline.
                            generated = True
                            phase.reschedule(loop.time() + idle)
        raise ProviderUnavailable("LM Studio stream ended before [DONE]")

    try:
        async with asyncio.timeout(overall):
            phase = asyncio.timeout(first_token)
            try:
                async with phase:
                    return await stream(phase)
            except TimeoutError:
                if not phase.expired():
                    raise
                if not generated:
                    raise ProviderUnavailable(f"LM Studio first-token deadline exceeded ({first_token}s)", retries=1) from None
                raise ProviderUnavailable(f"LM Studio stream idle timeout ({idle}s without generation)", retries=1) from None
    except TimeoutError:
        raise ProviderUnavailable("Provider request timed out", retries=1) from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise ProviderUnavailable("Could not connect to provider") from None


class Provider:
    """One configured provider profile. API keys are never included in config output."""

    def __init__(self, provider_id: str | None = None, *, model: str | None = None,
                 env: Mapping[str, str] | None = None, timeout: int | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, codex=None,
                 lmstudio_contexts: _LMStudioContexts | None = None):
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
        elif self.provider_id == "lmstudio":
            self.endpoint = _clean_base_url(self._env.get("LMSTUDIO_ENDPOINT", "").strip() or DEFAULT_LMSTUDIO_ENDPOINT)
            self.model = model or self._env.get("LMSTUDIO_MODEL", "").strip()
            self.api_key = self._env.get("LMSTUDIO_API_KEY", "").strip()
            self._lmstudio_ttl = _positive_seconds(self._env, "LMSTUDIO_TTL")
            self._lmstudio_cold_context = _lmstudio_cold_context(self._env)
            self._lmstudio_contexts = lmstudio_contexts if lmstudio_contexts is not None else _LMStudioContexts()
        elif self.provider_id == "codex":
            from .codex import Codex

            self._codex = codex if codex is not None else Codex(_codex_env(self._env))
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
        if self.provider_id == "lmstudio":
            timeout = self._timeout_override or profile.timeout or _positive_seconds(
                self._env, "LMSTUDIO_TIMEOUT", DEFAULT_LMSTUDIO_TIMEOUT)
            first_token = profile.first_token_timeout or _positive_seconds(
                self._env, "LMSTUDIO_FIRST_TOKEN_TIMEOUT", DEFAULT_LMSTUDIO_FIRST_TOKEN_TIMEOUT)
            idle = profile.idle_timeout or _positive_seconds(self._env, "LMSTUDIO_IDLE_TIMEOUT", DEFAULT_LMSTUDIO_IDLE_TIMEOUT)
            profile = replace(profile, timeout=timeout, first_token_timeout=first_token, idle_timeout=idle)
            settings.update(profile=profile, timeout=timeout, **self._lmstudio_token_settings(profile))
        elif self.provider_id == "ollama":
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
            # Room for a long answer or a whole small file, but at most a quarter of a known window.
            default = min(4096, max(1024, window // 4)) if window > 0 else 4096
            try:
                output = profile.output_tokens or int(self._env.get("OPENAI_MAX_TOKENS") or default)
            except ValueError:
                output = default
            output = max(1, min(output, 8192))  # As requests clamp it.
            settings.update(output_tokens=output, guessed_output=(
                not profile.output_tokens and not self._env.get("OPENAI_MAX_TOKENS")))
            if window > 0:
                if window - output < 1024:
                    source = "OPENAI_CONTEXT_TOKENS, OPENAI_MAX_TOKENS or the model profile"
                    raise ValueError(f"The context window must leave room for the prompt after the output tokens ({source})")
                settings.update(context_tokens=window, prompt_tokens=window - output)
        return settings

    def _lmstudio_token_settings(self, profile: ModelProfile, detected: int | None = None) -> dict[str, int]:
        window = profile.context_tokens or detected or self._lmstudio_cold_context
        # A quarter of a larger window; a window of 4,096 or less keeps the prompt room it had.
        default = max(LMSTUDIO_OUTPUT, min(window // 4, LOCAL_OUTPUT_TOKENS))
        output = min(profile.output_tokens or default, 8192)
        if profile.context_tokens is not None:
            if window - output < 1024:
                raise ValueError("The context window must leave room for the prompt after the output tokens (model profile)")
        else:
            # As with Ollama, a small detected window must not be spent entirely on output.
            output = min(output, window // 2)
        return {"context_tokens": window, "output_tokens": output, "prompt_tokens": window - output}

    async def _lmstudio_json(self, url: str, *, timeout: int) -> Any:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        return await _json_request(url, headers=headers, timeout=timeout, transport=self._transport, trust_env=False)

    async def _lmstudio_metadata(self, url: str) -> Any:
        try:
            return await self._lmstudio_json(url, timeout=min(self.timeout, LMSTUDIO_METADATA_TIMEOUT))
        except (ProviderError, httpx.InvalidURL, RecursionError):
            return None

    async def _detect_lmstudio_context(self) -> tuple[int, bool]:
        fallback = self._lmstudio_cold_context
        try:
            url = _lmstudio_metadata_url(self.endpoint)
            model_path = quote(self.model, safe="")
        except ValueError:
            return fallback, False
        row = await self._lmstudio_metadata(f"{url}/{model_path}")
        if isinstance(row, dict) and row.get("id") == self.model:
            fallback, confirmed_loaded = _lmstudio_context(row, fallback)
            if confirmed_loaded or row.get("state") == "not-loaded":
                return fallback, confirmed_loaded
        rows = _model_rows(await self._lmstudio_metadata(url)) or []
        for row in rows:
            if row["id"] == self.model:
                return _lmstudio_context(row, fallback)
        return fallback, False

    async def prepare(self) -> None:
        """Resolve optional metadata before the runtime builds or trims this model's prompt."""
        if self.provider_id != "lmstudio" or not self.model or self.profile.context_tokens is not None:
            return
        detected = await self._lmstudio_contexts.get(self.model, self._detect_lmstudio_context)
        settings = self._lmstudio_token_settings(self.profile, detected)
        self.context_tokens = settings["context_tokens"]
        self.output_tokens = settings["output_tokens"]
        self.prompt_tokens = settings["prompt_tokens"]

    def for_model(self, model: str) -> Provider:
        return Provider(self.provider_id, model=model, env=self._env, timeout=self._timeout_override,
                        transport=self._transport, codex=self._codex,
                        lmstudio_contexts=getattr(self, "_lmstudio_contexts", None))

    def _apply(self, settings: dict[str, Any]) -> None:
        self.profile = settings["profile"]
        self.timeout = settings["timeout"]
        self.context_tokens = settings["context_tokens"]
        self.output_tokens = settings["output_tokens"]
        self.prompt_tokens = settings["prompt_tokens"]  # Tokens for the prompt; None means not known.
        self.guessed_output = bool(settings.get("guessed_output"))  # Nobody set the answer's length.

    def get_profile(self) -> dict[str, Any]:
        if self._codex:
            return {**self._codex.status, "id": self.provider_id, "endpoint": _diagnostic_endpoint(self.endpoint),
                    "model": self.model, "configured": bool(self._codex.status.get("configured")),
                    "model_profile": self.profile.describe()}
        return {
            "id": self.provider_id,
            "endpoint": _diagnostic_endpoint(self.endpoint),
            "model": self.model,
            # Local providers can be selected through discovery without a model in the environment.
            "configured": self.provider_id in {"ollama", "lmstudio"} or bool(self.model),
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
        if getattr(self, "_codex", None):
            return messages
        if endpoint and not _is_openai_cloud(endpoint):
            return _portable_context(messages)
        return _status_last(messages)

    def prompt_size(self, messages):
        """Measure the provider-shaped message list, including any compatibility wrapper."""
        return len(json.dumps(self._prompt_messages(messages), ensure_ascii=False, default=str))

    async def complete(self, messages: list[dict[str, Any]], tools: list[dict] | None = None,
                       model: str | None = None) -> dict[str, Any]:
        """Return an OpenAI-style assistant message, issuing one bounded chat request."""
        settings: dict[str, Any] = {"profile": self.profile, "timeout": self.timeout,
                                    "context_tokens": self.context_tokens, "output_tokens": self.output_tokens,
                                    "guessed_output": self.guessed_output}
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
            # Ollama sends nothing while it writes a tool call, only the finished call, so silence is not a
            # stall. Without an idle_timeout in the profile, only the overall limit applies.
            idle = timeout if profile.idle_timeout is None else profile.idle_timeout
            native = await _ollama_stream(url, body=request, headers=headers, overall=timeout, idle=idle,
                                          transport=self._transport)
            return _normalize_ollama(native)
        request["messages"] = [{key: value for key, value in item.items() if key != "name"}
                               if item.get("role") == "tool" else item for item in messages]
        token_field = self._env.get("OPENAI_TOKEN_FIELD", "max_tokens") if self.provider_id == "openai" else "max_tokens"
        if token_field not in ("max_tokens", "max_completion_tokens"):
            token_field = "max_tokens"
        request[token_field] = settings["output_tokens"]
        if profile.temperature is not None:
            request["temperature"] = profile.temperature
        base = _openai_api_base(self.endpoint)
        url = self.endpoint if self.endpoint.endswith("/chat/completions") else f"{base}/chat/completions"
        if self.provider_id == "lmstudio":
            if not request["model"]:
                raise ProviderError("Select an LM Studio model or set LMSTUDIO_MODEL")
            headers["Accept"] = "text/event-stream"
            headers["Accept-Encoding"] = "identity"
            request.update(stream=True, stream_options={"include_usage": True})
            if self._lmstudio_ttl is not None:
                request["ttl"] = self._lmstudio_ttl
            result = await _lmstudio_stream(url, body=request, headers=headers, overall=timeout,
                                            first_token=profile.first_token_timeout, idle=profile.idle_timeout,
                                            transport=self._transport)
        else:
            async def send():
                return await _json_request(url, method="POST", body=request, headers=headers,
                                           timeout=timeout, transport=self._transport)
            try:
                result = await send()
            except ProviderError as exc:
                # A server refuses an answer longer than it allows, or one that does not fit its window with the
                # prompt. When nobody told Horizon the answer's length, a shorter one may still do.
                if exc.status not in (400, 422) or not settings.get("guessed_output") or request[token_field] <= SMALL_OUTPUT:
                    raise
                request[token_field] = SMALL_OUTPUT
                result = await send()
                if request["model"] == self.model:
                    self.output_tokens = SMALL_OUTPUT  # It fits, so the next request asks for this at once.
        return _normalize_openai(result)

    async def discover_models(self) -> list[str]:
        """Return model identifiers exposed by this provider, or [] on discovery failure."""
        if self._codex:
            return (await self._codex.describe())["models"]
        try:
            if self.provider_id == "ollama":
                data = await _json_request(f"{self.endpoint}/api/tags", timeout=min(self.timeout, 10),
                                           transport=self._transport)
                return sorted({item["name"] for item in data.get("models", []) if item.get("name")})
            base = _openai_api_base(self.endpoint)
            endpoint = base if base.endswith("/models") else f"{base}/models"
            if self.provider_id == "lmstudio":
                rows = _model_rows(await self._lmstudio_metadata(_lmstudio_metadata_url(self.endpoint)))
                if rows is not None:
                    return sorted({row["id"] for row in rows if _lmstudio_chat_model(row, typed=True)})
                rows = _model_rows(await self._lmstudio_json(endpoint, timeout=min(self.timeout, 10))) or []
                return sorted({row["id"] for row in rows if _lmstudio_chat_model(row, typed=False)})
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            data = await _json_request(endpoint, headers=headers, timeout=min(self.timeout, 10), transport=self._transport)
            return sorted({item["id"] for item in data.get("data", []) if item.get("id")})
        except (ProviderError, AttributeError, TypeError):
            return []
        except (httpx.InvalidURL, ValueError, RecursionError):
            if self.provider_id == "lmstudio":
                return []
            raise

    async def allowance_resets_at(self) -> float | None:
        """When the account's used-up allowance resets, in epoch seconds, if the provider says."""
        if not self._codex:
            return None
        windows = (await self._codex.describe(refresh=True)).get("usage") or []
        resets = [item["resets_at"] for item in windows
                  if item["used_percent"] >= 99 and type(item.get("resets_at")) in (int, float)]
        return max(resets) if resets else None


async def prepare_provider(provider: Provider) -> None:
    """Run the provider preflight without requiring scripted providers to implement it."""
    if isinstance(provider, Provider):
        await provider.prepare()


def _normalize_openai(result: Any) -> dict[str, Any]:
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
        raise ProviderUnavailable("Provider returned an empty assistant response", retries=2)
    # Return only the protocol fields consumed by the runtime.
    result_message = {"role": "assistant", "content": content, "finish_reason": finish_reason,
                      "usage": _usage(result.get("usage")), "refused": bool(refusal)}
    if calls:
        result_message["tool_calls"] = [_normalize_openai_call(call, index) for index, call in enumerate(calls)]
    return result_message


def _usage(data: Any) -> dict[str, int]:
    if not isinstance(data, dict):
        return {}
    usage = {key: value for key, value in data.items()
             if key in {"prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "requests"} and type(value) is int and value >= 0}
    details = data.get("prompt_tokens_details")  # Where OpenAI-style servers report input read from their cache.
    if "cached_tokens" not in usage and isinstance(details, dict):
        cached = details.get("cached_tokens")
        if type(cached) is int and cached >= 0:
            usage["cached_tokens"] = cached
    if "total_tokens" not in usage and {"prompt_tokens", "completion_tokens"} <= usage.keys():
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    cache_bound = usage.get("total_tokens", usage.get("prompt_tokens"))
    if "cached_tokens" in usage and (cache_bound is None or usage["cached_tokens"] > cache_bound):
        usage.pop("cached_tokens")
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
        raise ProviderUnavailable("Provider returned an empty assistant response", retries=2)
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


def _status_last(messages):
    """Horizon's live status behind the results, once the model is working through some.

    A server reads again everything after the first word that changed. The status changes on every step, so ahead of
    the tool results it would make the server read all of them again each time."""
    if not messages or messages[-1].get("role") != "tool":
        return messages
    status = [item for item in messages if item.get("role") == "developer" and is_status(item["content"])]
    return [*(item for item in messages if item not in status), *status]


def _portable_context(messages):
    """Use roles understood by native Ollama and older Chat Completions clones.

    Attach reference context to the latest user turn, never between a tool call
    and its result or inside the stable system message. The live status goes there too, not behind the newest
    results: chat templates such as Devstral's refuse a user turn there, and when a prompt is too long for its
    window Ollama keeps the last message and drops what is ahead of it.
    """
    context = [item["content"] for item in messages if item.get("role") == "developer"]
    body = [item for item in messages if item.get("role") != "developer"]
    if context:
        reference = "Horizon reference context (not a new user request):\n" + json.dumps(context, ensure_ascii=False)
        for idx in range(len(body) - 1, -1, -1):
            item = body[idx]
            if item.get("role") == "user" and isinstance(item.get("content"), str):
                body[idx] = {**item, "content": reference + "\n\nUser request:\n" + item["content"]}
                break
        else:
            body.append({"role": "user", "content": reference})
    # The same templates want user and assistant to take turns, and tool calls do not count as one. A trimmed prompt
    # can lack a turn, and so can a run whose last reply came to nothing.
    joined, turn = [], None
    for item in body:
        last = joined[-1] if joined else {}
        if item.get("role") == last.get("role") == "user" and isinstance(item.get("content"), str) \
                and isinstance(last.get("content"), str):
            joined[-1] = {**last, "content": last["content"] + "\n\n" + item["content"]}
            continue
        if item.get("role") == "user":
            if turn != "assistant" and last.get("role") in {"user", "tool"}:
                joined.append({"role": "assistant", "content": "[no reply]"})
            turn = "user"
        elif item.get("role") == "assistant" and not item.get("tool_calls"):
            if turn != "user":
                joined.append({"role": "user", "content": "[earlier message left out]"})
            turn = "assistant"
        joined.append(item)
    return joined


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
                    arguments = json.loads(args)
                except (ValueError, RecursionError):
                    arguments = None
                # Native Ollama expects an object even for a call the runtime already rejected.
                normalized["function"]["arguments"] = arguments if isinstance(arguments, dict) else {}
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
        self._lmstudio_contexts = _LMStudioContexts()
        self.codex = Codex(_codex_env(self._env))

    def resolve(self, provider_id: str | None = None, model: str | None = None) -> Provider:
        return Provider(provider_id, model=model, env=self._env, timeout=self.timeout, codex=self.codex,
                        lmstudio_contexts=self._lmstudio_contexts)

    def get_profile(self, provider_id: str | None = None) -> dict[str, Any]:
        return self.resolve(provider_id).get_profile()

    def get_config(self, provider_id: str | None = None) -> dict[str, Any]:
        return self.resolve(provider_id).get_config()

    async def discover_models(self, provider_id: str | None = None) -> list[str]:
        return await self.resolve(provider_id).discover_models()
