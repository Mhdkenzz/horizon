"""Deterministic, reviewable skill drafts derived from successful task episodes."""

from __future__ import annotations

import json
import re
from typing import Any

from .redaction import is_secret_key as _is_secret_key
from .redaction import sanitize_json_value as _sanitize_json_value
from .redaction import sanitize_text as _sanitize_text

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
    return store.create_skill(title, description, instructions, episode_id)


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
