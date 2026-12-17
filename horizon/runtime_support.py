"""Shared sanitization and provider error formatting for the runtime."""

from __future__ import annotations

import json
import re
from typing import Any

from .providers import ProviderError


def _safe_error(exc: Exception) -> str:
    if isinstance(exc, ProviderError):
        return str(exc)[:500]
    return (str(exc) or exc.__class__.__name__)[:500]


_SECRET_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"authorization|auth|password|passwd|secret|credential|client[_-]?secret|"
    r"private[_-]?key|session[_-]?token|cookie)(?:$|[_-])"
)


_SECRET_PATTERNS = (
    re.compile(r"(?i)\bAuthorization\s*[:=]\s*Bearer\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{24,}={0,2}"),
    re.compile(r"(?i)(?P<prefix>[\"']?(?P<key>[A-Za-z][A-Za-z0-9_.-]*)[\"']?\s*[:=]\s*)(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;{}\[\]\"']+)"),
    re.compile(r"\b(?:sk|pk|rk)[_-](?:live[_-])?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


def _is_secret_key(value: str) -> bool:
    normalized = value.strip("\"'").lower()
    if _SECRET_KEY.search(normalized):
        return True
    # Also recognize common environment variable prefixes such as OPENAI_API_KEY.
    for suffix in ("api_key", "apikey", "access_token", "refresh_token", "id_token",
                   "authorization", "auth", "password", "passwd", "secret", "credential",
                   "client_secret", "private_key", "session_token", "cookie"):
        if normalized.endswith("_" + suffix) or normalized.endswith("-" + suffix):
            return True
    return False


def _bounded_int(text):
    return int(text) if len(text) <= 4000 else text


def _sanitize_text(value: str, depth: int = 0) -> str:
    if depth > 20:
        return "[redacted nested content]"
    stripped = value.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            # Huge integers stay text, so a document holding one is still redacted field by field.
            parsed = json.loads(value, parse_int=_bounded_int)
        except (ValueError, TypeError):
            pass
        else:
            return json.dumps(_sanitize_json_value(parsed, depth + 1), ensure_ascii=False)
    text = value
    for pattern in _SECRET_PATTERNS:
        if "prefix" not in pattern.groupindex:
            text = pattern.sub("[redacted]", text)
            continue

        def replace(match: re.Match) -> str:
            prefix, key, raw_value = match.group("prefix", "key", "value")
            if _is_secret_key(key):
                return prefix + "\"[redacted]\""
            # Containers are not consumed by the generic pattern, so their fields
            # are visited independently. Decode quoted strings to catch nested JSON.
            if raw_value.startswith('"'):
                try:
                    decoded = json.loads(raw_value)
                except (json.JSONDecodeError, TypeError):
                    return match.group(0)
                sanitized = _sanitize_text(decoded, depth + 1)
                return prefix + (json.dumps(sanitized, ensure_ascii=False)
                                 if sanitized != decoded else raw_value)
            if raw_value.startswith("'") and len(raw_value) >= 2:
                inner = raw_value[1:-1]
                sanitized = _sanitize_text(inner, depth + 1)
                if sanitized != inner:
                    escaped = sanitized.replace("\\", "\\\\").replace("'", "\\'")
                    return prefix + "'" + escaped + "'"
                return match.group(0)
            sanitized = _sanitize_text(raw_value, depth + 1)
            return prefix + sanitized

        text = pattern.sub(replace, text)
    return text


def _sanitize_json_value(value: Any, depth: int) -> Any:
    if depth > 20:
        return "[redacted nested content]"
    if isinstance(value, dict):
        return {
            key: ("[redacted]" if _is_secret_key(str(key))
                  else _sanitize_json_value(item, depth + 1))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_json_value(item, depth + 1) for item in value]
    if isinstance(value, str):
        return _sanitize_text(value, depth + 1)
    return value


def _safe_episode_text(value: Any, limit: int) -> str:
    return _sanitize_text(str(value or ""))[:limit]
