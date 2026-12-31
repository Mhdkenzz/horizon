"""Shared credential redaction for persisted and generated text."""

from __future__ import annotations

import json
import re
from typing import Any

_SECRET_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"authorization|auth|password|passwd|secret|credential|client[_-]?secret|"
    r"private[_-]?key|session[_-]?token|cookie)(?:$|[_-])"
)
# The address and key patterns try each run of name characters once, from its start. Trying again from every letter
# takes minutes on a long unbroken text, such as base64 or minified code, and all of Horizon waits for it.
_SECRET_PATTERNS = (
    re.compile(r"(?im)(?P<prefix>\bAuthorization\s*[:=]\s*)[^\r\n\"']*"),
    re.compile(r"(?i)(?P<scheme>(?<![a-z0-9+.-])[0-9+.-]*[a-z][a-z0-9+.-]*://)[^\s/@?#\"']+@"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{24,}={0,2}"),
    re.compile(r"(?i)(?P<prefix>(?<![a-z0-9_.-])[0-9_.-]*(?P<key>[A-Za-z][A-Za-z0-9_.-]*)(?:[\"']?\s*[:=]\s*(?P<bold>(?:\*\*|__)[ \t]+)?|(?P<closed>\*\*[ \t]*:[ \t]*)))(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;{}\[\]\"']+)"),
    re.compile(r"\b(?:sk|pk|rk)[_-](?:live[_-])?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\b(?:github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{20,}|xox[abeoprs]-[A-Za-z0-9-]{20,}|npm_[A-Za-z0-9]{36,}|"
               r"hf_[A-Za-z0-9]{30,}|AIza[A-Za-z0-9_-]{35}|(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9]))"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"-----BEGIN (?:[A-Z]{2,9} )?PRIVATE KEY-----(?:(?!-----BEGIN )[\s\S])*?-----END (?:[A-Z]{2,9} )?PRIVATE KEY-----"),
    # The same key when the text was cut before its end.
    re.compile(r"-----BEGIN (?:[A-Z]{2,9} )?PRIVATE KEY-----(?:\s|\\n)+[A-Za-z0-9+/=]{16}[A-Za-z0-9+/=\s\\]*"),
)
MARK = "[redacted]"
URL_MARK = "***@"  # In place of the name and password in an address.

# "token" alone also names page cursors, parser tokens and counts, so its value has to look like a key as well.
_TOKEN_KEY = re.compile(r"(?i)(?:^|[_-])token$")
_CURSOR_KEY = re.compile(r"(?i)page|next|prev|continu|cursor|sync|cancel")
_KEY_LIKE = re.compile(r"(?=[^0-9]*[0-9])(?=[^A-Za-z]*[A-Za-z])[A-Za-z0-9_.+/=~:-]{16,}")
# Code that only names a secret: a type, an empty value, a lookup or a call. Hiding it tells the model that the file
# says something else, and an edit made from that would break the file.
_CODE_VALUE = re.compile(
    r"(?:None|null|nil|undefined|[Tt]rue|[Ff]alse)[)|]*"
    r"|(?:os\.environ|process\.env|import\.meta\.env|self|this)(?:\.[A-Za-z_]+)*[)]*(?:\(\)?)?"
    r"|(?:os\.)?getenv\("
    r"|(?:get|load|read|fetch|make|create|generate)(?:_[a-z]+)*\([a-z_.]*\)*"
    r"|\$[A-Z_][A-Z0-9_]*")
_TYPE_NAME = re.compile(r"(?:str|bytes|int|bool|string|String|SecretStr|Any)[)|]*")  # After a colon, not after "=".

# How a remark under a heading such as "**Password:**" starts.
_REMARK = re.compile(r"(?i)a|an|as|ask|at|by|can|for|from|get|how|if|in|is|it|kept|must|never|no|none|not|on|only|please|see|set|"
                     r"stored|the|there|these|this|to|use|used|we|when|where|you|your")


def is_secret_key(value: str) -> bool:
    normalized = value.strip("\"'").lower()
    if _SECRET_KEY.search(normalized):
        return True
    for suffix in ("api_key", "apikey", "access_token", "refresh_token", "id_token",
                   "authorization", "auth", "password", "passwd", "secret", "credential",
                   "client_secret", "private_key", "session_token", "cookie"):
        if normalized.endswith("_" + suffix) or normalized.endswith("-" + suffix):
            return True
    return False


def _holds_secret(key: str, value: Any) -> bool:
    """Whether the value stored under this name is a secret. An empty value, a yes or a no hides nothing."""
    if value is None or isinstance(value, bool) or value == "":
        return False
    return is_secret_key(key) or (isinstance(value, str) and _TOKEN_KEY.search(key) is not None
                                  and not _CURSOR_KEY.search(key) and _KEY_LIKE.fullmatch(value) is not None)


def _bounded_int(text: str) -> int | str:
    return int(text) if len(text) <= 4000 else text


def sanitize_text(value: str, depth: int = 0) -> str:
    if depth > 20:
        return "[redacted nested content]"
    stripped = value.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(value, parse_int=_bounded_int)
        except (ValueError, TypeError, RecursionError):
            pass
        else:
            sanitized = sanitize_json_value(parsed, depth + 1)
            if sanitized == parsed:
                return value
            return json.dumps(sanitized, ensure_ascii=False)
    text = value
    for pattern in _SECRET_PATTERNS:
        if "prefix" not in pattern.groupindex:
            if "scheme" in pattern.groupindex:
                text = pattern.sub(lambda match: match.group("scheme") + URL_MARK, text)
            else:
                text = pattern.sub("[redacted]", text)
            continue

        def replace(match: re.Match) -> str:
            prefix = match.group("prefix")
            if "key" not in pattern.groupindex:
                return prefix + "[redacted]"
            key, raw_value = match.group("key", "value")
            if key is None:
                return prefix + "[redacted]"
            quoted = raw_value[0] in "\"'"
            if _holds_secret(key, raw_value[1:-1] if quoted else raw_value.split("&")[0]):
                # In "**Password:** see the vault" a remark follows the heading, and in "**Password:**" nothing does.
                # Any other word is taken for the password.
                remark = raw_value in ("**", "__") or ((match.group("bold") or match.group("closed")) and _REMARK.fullmatch(raw_value)
                                                       and re.compile(r"[ \t]+[^\s*_]").match(match.string, match.end()))
                typed = prefix.rstrip().endswith(":") and _TYPE_NAME.fullmatch(raw_value)
                if not quoted and (remark or typed or _CODE_VALUE.fullmatch(raw_value)):
                    return match.group(0)
                return prefix + "\"[redacted]\""
            if raw_value.startswith('"'):
                try:
                    decoded = json.loads(raw_value)
                except (json.JSONDecodeError, TypeError):
                    return match.group(0)
                sanitized = sanitize_text(decoded, depth + 1)
                return prefix + (json.dumps(sanitized, ensure_ascii=False)
                                 if sanitized != decoded else raw_value)
            if raw_value.startswith("'") and len(raw_value) >= 2:
                inner = raw_value[1:-1]
                sanitized = sanitize_text(inner, depth + 1)
                if sanitized != inner:
                    escaped = sanitized.replace("\\", "\\\\").replace("'", "\\'")
                    return prefix + "'" + escaped + "'"
                return match.group(0)
            sanitized = sanitize_text(raw_value, depth + 1)
            return prefix + sanitized

        text = pattern.sub(replace, text)
    return text


# In notes a password can have several words, and only the end of its line ends it. In code or a command the rest of the
# line is something else, so this is for notes alone. A value on the next line counts, but not a heading that follows.
_NOTED_SECRET = re.compile(
    r"(?i)(?P<label>(?:password|passwd|passphrase|secret|credential)(?:[_-][\w-]{0,40})?[\"'`*_]*[ \t]*[:=][ \t]*+(?:(?:\*\*|__)(?=\s))?)"
    r"(?P<gap>[ \t]*(?=\S)|\s*\n[ \t]*(?=[^\s#]))(?![\s*_]*(?:[\r\n]|\Z))"
    r"(?:```[\s\S]*?(?:```|\Z))?[^\r\n]*")


def sanitize_notes(value: str) -> str:
    """The owner's notes without secrets."""
    return sanitize_text(_NOTED_SECRET.sub(lambda match: f'{match["label"]}{match["gap"]}"{MARK}"', value))


def sanitize_json_value(value: Any, depth: int = 0) -> Any:
    if depth > 20:
        return "[redacted nested content]"
    if isinstance(value, dict):
        return {
            key: ("[redacted]" if _holds_secret(str(key), item)
                  else sanitize_json_value(item, depth + 1))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_json_value(item, depth + 1) for item in value]
    if isinstance(value, str):
        return sanitize_text(value, depth + 1)
    return value
