"""Deterministic, reviewable skill drafts derived from successful task episodes."""

from __future__ import annotations

import json
import re
from typing import Any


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
    for suffix in ("api_key", "apikey", "access_token", "refresh_token", "id_token",
                   "authorization", "auth", "password", "passwd", "secret", "credential",
                   "client_secret", "private_key", "session_token", "cookie"):
        if normalized.endswith("_" + suffix) or normalized.endswith("-" + suffix):
            return True
    return False
_SAFE_PATH = re.compile(
    r"(?:/|\.{1,2}/)?[A-Za-z0-9_-][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*"
)
_UNSAFE_BASENAMES = {".env", "id_rsa", "id_ed25519", "credentials", "secrets"}
_WORD = re.compile(r"[^\w -]+", re.UNICODE)


def propose_skill(store: Any, episode: dict[str, Any]) -> dict[str, Any] | None:
    """Create one deterministic draft for a succeeded episode, if eligible."""
    if not isinstance(episode, dict) or episode.get("outcome") != "succeeded":
        return None
    episode_id = episode.get("id")
    if not episode_id:
        return None
    goal = _clean(episode.get("goal"), 600)
    result = _clean(episode.get("result"), 800)
    title = _title(goal)
    description = _sentence(goal, result)
    steps = _tool_steps(store, episode)
    if steps:
        instructions = "Review and adapt this observed procedure before use:\n" + "\n".join(
            f"{index}. {step}" for index, step in enumerate(steps, 1)
        )
    else:
        instructions = (
            "Draft from one successful task episode; no tool procedure was observed. "
            "Review and edit this general guidance before use:\n"
            f"- Goal: {goal or 'Complete the task carefully.'}\n"
            f"- Reported result: {result or 'The user marked the task successful.'}"
        )
    return store.create_skill(title, description, instructions, episode_id,
                              provenance="deterministic draft from a user-approved episode")


def _tool_steps(store: Any, episode: dict[str, Any]) -> list[str]:
    run_id = episode.get("run_id")
    if not run_id or not callable(getattr(store, "events", None)):
        return []
    starts: dict[str, dict[str, Any]] = {}
    steps: list[str] = []
    seen: set[str] = set()
    for event in store.events(run_id):
        kind, data = event.get("kind"), event.get("data") or {}
        call_id = str(data.get("tool_call_id") or "")
        if kind == "tool_started" and call_id:
            starts[call_id] = data
        elif kind == "tool_result" and call_id and call_id not in seen:
            seen.add(call_id)
            start = starts.get(call_id, {})
            result = data.get("result")
            if not isinstance(result, dict) or result.get("error"):
                continue
            arguments = start.get("arguments")
            if _contains_credentials(arguments) or _contains_credentials(result):
                continue
            tool = _clean(data.get("tool") or start.get("tool"), 80)
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", tool):
                continue
            evidence = _safe_paths(arguments) + _safe_paths(result)
            unique = list(dict.fromkeys(evidence))[:3]
            step = f"Use {tool}"
            if unique:
                step += " with relevant path(s): " + ", ".join(unique)
            steps.append(step + ".")
            if len(steps) >= 8:
                break
    return steps


def _safe_paths(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            # Only path-like fields are eligible; command arguments and output are excluded.
            if re.search(r"(?i)(?:^|_)(?:path|file|directory|dir)(?:$|_)", str(key)):
                found.extend(_safe_paths(item))
            elif isinstance(item, dict):
                found.extend(_safe_paths(item))
    elif isinstance(value, list):
        for item in value[:10]:
            found.extend(_safe_paths(item))
    elif isinstance(value, str) and len(value) <= 180:
        candidate = value.strip()
        components = [part.lower() for part in candidate.lstrip("/").removeprefix("./").removeprefix("../").split("/")]
        unsafe_component = any(
            part in _UNSAFE_BASENAMES or part.startswith(".env")
            or part.endswith((".pem", ".p12", ".pfx", ".key"))
            for part in components
        )
        if (_SAFE_PATH.fullmatch(candidate) and not unsafe_component
                and not _contains_credentials(candidate)):
            found.append(candidate)
    return found[:5]


def _contains_credentials(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if _is_secret_key(str(key)) or _contains_credentials(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_contains_credentials(item) for item in value)
    if isinstance(value, str):
        return _sanitize_text(value) != value
    return False


def _sanitize_text(value: str, depth: int = 0) -> str:
    if depth > 20:
        return "[redacted nested content]"
    stripped = value.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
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
            return prefix + _sanitize_text(raw_value, depth + 1)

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


def _clean(value: Any, limit: int) -> str:
    text = _sanitize_text(str(value or ""))
    return " ".join(text.split())[:limit].strip()


def _title(goal: str) -> str:
    words = _WORD.sub("", goal).split()
    if not words:
        return "Successful task workflow"
    title = " ".join(words[:8]).strip(" -")
    return title[:80] or "Successful task workflow"


def _sentence(goal: str, result: str) -> str:
    description = f"A user-approved workflow for: {goal or 'a completed task'}."
    if result:
        description += f" Observed outcome: {result}"
    return description[:1_000]


MODEL_PROVENANCE = "model-written draft from a user-approved episode"
MAX_SKILL_CHARS = 1500

_WRITER_PROMPT = (
    "You write short, reusable skills for a coding agent. From the task and tool trace below, write one "
    "general skill that would help with similar future tasks. Reply with ONLY a JSON object: "
    '{"name": "<=60 chars", "description": "one line", "when_to_use": "one sentence", '
    '"steps": ["3 to 8 short imperative steps"]}. Keep the whole skill under 1200 characters. '
    "Never include secrets, credentials, or user-specific values."
)


def _parse_skill_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _model_skill(text: str) -> tuple[str, str, str] | None:
    """Validate model output into (title, description, instructions), or None if unusable."""
    data = _parse_skill_json(text)
    if not data:
        return None
    name, description, when = (" ".join(str(data.get(key) or "").split()) for key in ("name", "description", "when_to_use"))
    steps = data.get("steps")
    if not isinstance(steps, list):
        return None
    steps = [" ".join(str(step).split()) for step in steps if isinstance(step, (str, int, float)) and str(step).strip()]
    if not (name and description and when and 2 <= len(steps) <= 12):
        return None
    instructions = f"When to use: {when}\nSteps:\n" + "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1))
    if len(name) > 80 or len(description) > 300 or len(instructions) > MAX_SKILL_CHARS:
        return None
    # Anything the redactor would change means the model echoed a secret; do not keep it.
    if any(_sanitize_text(value) != value for value in (name, description, instructions)):
        return None
    return name, description, instructions


async def write_skill_with_model(store: Any, episode: dict[str, Any], provider: Any) -> tuple[str, str, str] | None:
    """One model call that turns a redacted task and tool trace into a skill; None on any failure."""
    try:
        steps = _tool_steps(store, episode)
        trace = "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1)) or "(no tool calls observed)"
        content = (f"Task: {_clean(episode.get('goal'), 800)}\nOutcome: {_clean(episode.get('result'), 800)}\n"
                   f"Tool trace:\n{trace}")
        reply = await provider.complete([{"role": "system", "content": _WRITER_PROMPT},
                                         {"role": "user", "content": content}], None)
        return _model_skill(str(reply.get("content") or "") if isinstance(reply, dict) else "")
    except Exception:  # Drafting is best effort; the deterministic draft stays.
        return None


async def improve_draft(store: Any, skill: dict[str, Any] | None, episode: dict[str, Any] | None,
                        provider: Any) -> dict[str, Any] | None:
    """Replace a deterministic draft with a model-written one. Returns the updated skill, else None."""
    if not skill or not episode or skill.get("status") != "draft" or skill.get("provenance") == MODEL_PROVENANCE:
        return None
    written = await write_skill_with_model(store, episode, provider)
    if written is None:
        return None
    from .store import skill_hash
    return store.set_skill_draft(skill["id"], *written, MODEL_PROVENANCE, expect_hash=skill_hash(skill))
