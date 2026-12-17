"""Shared sanitization and provider error formatting for the runtime."""

from __future__ import annotations

from typing import Any

from .providers import ProviderError
from .redaction import is_secret_key as _is_secret_key  # noqa: F401  (re-exported for callers)
from .redaction import sanitize_json_value as _sanitize_json_value, sanitize_text as _sanitize_text


def _safe_error(exc: Exception) -> str:
    if isinstance(exc, ProviderError):
        return _sanitize_text(str(exc))[:500]
    return _sanitize_text(str(exc) or exc.__class__.__name__)[:500]


def _safe_episode_text(value: Any, limit: int) -> str:
    return _sanitize_text(str(value or ""))[:limit]
