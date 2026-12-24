"""Optional text embeddings for semantic memory search, served by Ollama's /api/embed."""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import threading
import time
from array import array
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_EMBED_MODEL = "nomic-embed-text"
FAILURE_COOLDOWN_SECONDS = 60.0
log = logging.getLogger(__name__)
_warned_endpoints: set[str] = set()


def _is_loopback(endpoint: str) -> bool:
    host = (urlsplit(endpoint).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_endpoint(endpoint: str) -> None:
    """Raise ValueError unless the endpoint is a well-formed http(s) URL with a host."""
    try:
        parts = urlsplit(endpoint)
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError as exc:
        raise ValueError("malformed embeddings endpoint URL") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("embeddings endpoint must be an http(s) URL with a host")


def pack(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def unpack(blob: bytes | None) -> list[float] | None:
    if not blob or len(blob) % 4:
        return None
    values = array("f")
    values.frombytes(bytes(blob))
    return list(values)


def normalize(vector: list[float]) -> list[float] | None:
    norm = math.sqrt(sum(value * value for value in vector))
    if not norm or not math.isfinite(norm):
        return None
    return [value / norm for value in vector]


def cosine(left: list[float], right: list[float]) -> float:
    """Cosine similarity; 0 for empty or mismatched vectors."""
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


class OllamaEmbedder:
    """Synchronous embedder. Returns None on any failure and backs off briefly so an absent
    Ollama never slows or fails memory operations."""

    def __init__(self, endpoint: str | None = None, model: str | None = None, *,
                 timeout: float = 5.0, transport: httpx.BaseTransport | None = None):
        self.endpoint = (endpoint or os.environ.get("OLLAMA_ENDPOINT") or "http://127.0.0.1:11434").strip().rstrip("/")
        _validate_endpoint(self.endpoint)
        self.model = model or os.environ.get("HORIZON_EMBED_MODEL") or DEFAULT_EMBED_MODEL
        if not _is_loopback(self.endpoint) and self.endpoint not in _warned_endpoints:
            _warned_endpoints.add(self.endpoint)
            log.warning("Embeddings endpoint %s is not a loopback address: memory text will be sent there",
                        urlsplit(self.endpoint).hostname)
        self.timeout = timeout
        self._transport = transport
        self._down_until = 0.0
        self._lock = threading.Lock()

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        if not texts or time.monotonic() < self._down_until:
            return None
        try:
            with httpx.Client(timeout=self.timeout, transport=self._transport, follow_redirects=False,
                              trust_env=False) as client:
                response = client.post(self.endpoint + "/api/embed",
                                       json={"model": self.model, "input": [text[:4_000] for text in texts]})
            response.raise_for_status()
            vectors = response.json()["embeddings"]
            if len(vectors) != len(texts):
                raise ValueError("embedding count mismatch")
            result = [[float(x) for x in vector] for vector in vectors]
            if any(not vector for vector in result):
                raise ValueError("empty embedding")
            return result
        except Exception as exc:
            log.warning("Embedding failed (%s); memory search uses keywords only for %d seconds",
                        type(exc).__name__, FAILURE_COOLDOWN_SECONDS)
            with self._lock:
                self._down_until = time.monotonic() + FAILURE_COOLDOWN_SECONDS
            return None


def default_embedder(env: dict[str, str] | None = None) -> Any:
    """The configured embedder, or None when HORIZON_EMBED=0 disables embeddings."""
    env = os.environ if env is None else env
    if str(env.get("HORIZON_EMBED", "1")).strip().lower() in {"0", "false", "off", "no"}:
        return None
    try:
        return OllamaEmbedder(endpoint=env.get("OLLAMA_ENDPOINT") or None, model=env.get("HORIZON_EMBED_MODEL") or None)
    except ValueError as exc:
        log.warning("Embeddings disabled, falling back to keyword memory search: %s", exc)
        return None
