"""Per-model settings: request limits, run budgets and prompt guidance that suit each kind of model.

Horizon used one timeout, context size and budget for every model. A small local model needs a longer
timeout, more context than Ollama's default and tighter guidance; a hosted model needs none of that.
Profiles are matched by provider and a glob on the model name, first match wins. Entries from the JSON
file named by HORIZON_MODEL_PROFILES are tried before the built-in ones, so any of them can be replaced.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from .leadtools import LEAD_TOOLS

SMALL_MODEL_GUIDANCE = (
    "Work in small steps and make exactly one tool call per reply through the tool-calling interface. "
    "For repository tasks: read the files the task names, change them with replace_text, or write_file for a "
    "new file. When several files need the same change, read one and edit it before you read the next. "
    "Do not repeat a call that already gave you its result. Then run "
    "run_verification with the ids of criteria that share one check; criteria bound to different checks "
    "need a separate run_verification call per check. A passing run_verification of a criterion's own check "
    "verifies that criterion by itself; call check_criterion with the step_id from the latest successful "
    "result only for criteria it does not report as verified, and verify again after any edit. "
    "Finish with a one-line summary and no tool call. If you stop with work or verification still missing, "
    "start the summary with 'Incomplete:' and say what is missing.")

# The few coding tools a small model needs; every extra schema costs it context and turns. There is no
# apply_patch: small models rarely write a valid diff, and resend the same broken one. Only a lead is offered the
# thread tools, and it has no others.
SMALL_MODEL_TOOLS = ("list_files", "read_file", "search_code", "replace_text", "write_file",
                     "run_verification", "check_criterion", "load_skill", *LEAD_TOOLS)

# A 4B model on a laptop GPU writes 3 to 5 tokens a second. A full reply has to finish within the reply limit, so
# that a runaway one is cut off and answered with a notice, rather than ending the run as a timeout.
LOCAL_OUTPUT_TOKENS = 2048
LOCAL_REPLY_SECONDS = 900
LOCAL_BUDGETS = {"chat": {"seconds": 900}, "coding": {"seconds": 1800, "model_turns": 50, "tool_calls": 40}}

# Every tool name a run can expose; tools_allow may only name these.
KNOWN_TOOLS = frozenset({
    "list_files", "read_file", "search_code", "replace_text", "write_file", "move_file", "delete_file", "restore_file",
    "run_code", "view_page",
    "apply_patch", "run_verification",
    "check_tests", "check_criterion", "run_command", "workspace_status", "tool_status", "load_skill", "read_artifact",
    "remember_memory", "start_goal", "continue_goal", "start_coding_task", "start_thread",
    "message_thread", "read_thread", "stop_thread", "ask_helpers", "web_search", "web_fetch", "browser_search",
    "browser_open", "search_past_chats", "message_agent", "read_team_chat",
    "next_step", "decide_step", "save_rule", "read_stopped_thread", "set_end_goal"})

FIELDS = {"timeout", "first_token_timeout", "context_tokens", "output_tokens", "temperature", "text_tool_calls", "budgets",
          "instructions", "stop_nudges", "reviews", "review_seconds", "confirm_shared_checks", "extensions",
          "idle_timeout", "keep_alive", "tools_allow"}
MODES = {"chat", "coding"}


@dataclass(frozen=True)
class ModelProfile:
    name: str
    timeout: int | None = None  # Seconds to wait for one model reply: the overall cap.
    idle_timeout: int | None = None  # Ollama: between bytes, none by default; LM Studio: between deltas.
    keep_alive: str | int | None = None  # Ollama keep_alive: how long the model stays loaded, such as "30m".
    context_tokens: int | None = None  # Ollama num_ctx: the whole window, prompt plus output.
    output_tokens: int | None = None  # Ollama num_predict.
    temperature: float | None = None
    text_tool_calls: bool = False  # Accept tool calls the model wrote as text instead of structured calls.
    budgets: dict[str, dict[str, int]] = field(default_factory=dict)  # Defaults per mode, under user overrides.
    instructions: str = ""  # Extra system-prompt guidance.
    stop_nudges: int = 2  # Times a coding run may be sent back to work when it stops with criteria unverified.
    reviews: int = 2  # Most reviews of finished coding work per run; each is one model call. 0 turns them off.
    review_seconds: int = 300  # The longest one review may take.
    extensions: int = 2  # Times each run budget the user did not set may grow by its first size, given progress.
    tools_allow: tuple[str, ...] | None = None  # None keeps every tool permitted by the run.
    first_token_timeout: int | None = None  # LM Studio: cold load and wait for the first generated delta.
    confirm_shared_checks: bool = False  # Don't auto-sign off several requirements from one fallback check.

    def budgets_for(self, mode: str) -> dict[str, int]:
        return dict(self.budgets.get("coding" if mode == "coding" else "chat", {}))

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "timeout": self.timeout, "idle_timeout": self.idle_timeout,
                **({"first_token_timeout": self.first_token_timeout} if self.first_token_timeout is not None else {}),
                "keep_alive": self.keep_alive, "context_tokens": self.context_tokens,
                "output_tokens": self.output_tokens, "temperature": self.temperature,
                "text_tool_calls": self.text_tool_calls, "budgets": self.budgets,
                "instructions": bool(self.instructions), "stop_nudges": self.stop_nudges, "reviews": self.reviews,
                "confirm_shared_checks": self.confirm_shared_checks,
                "review_seconds": self.review_seconds,
                "extensions": self.extensions,
                "tools_allow": list(self.tools_allow) if self.tools_allow is not None else None}

    def identity(self) -> dict[str, Any]:
        """``describe`` plus a hash of the instructions, to tell saved results apart. Not shown to anyone."""
        return {**self.describe(), "instructions": hashlib.sha256(self.instructions.encode()).hexdigest()}


# Parameter counts in local model IDs, such as qwen3:4b-instruct or qwen/qwen3-4b.
_SIZE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)b(?![a-z])", re.IGNORECASE)
SMALL_MODEL_BILLIONS = 9


def model_billions(model: str) -> float | None:
    sizes = [float(match) for match in _SIZE.findall(model or "")]
    return max(sizes) if sizes else None


def _builtin(provider: str, model: str) -> ModelProfile:
    if provider == "ollama":
        profile = ModelProfile("ollama", timeout=LOCAL_REPLY_SECONDS, keep_alive="30m", context_tokens=16384,
                               output_tokens=LOCAL_OUTPUT_TOKENS, text_tool_calls=True,
                               review_seconds=LOCAL_REPLY_SECONDS,
                               budgets={**LOCAL_BUDGETS,
                                        "coding": {**LOCAL_BUDGETS["coding"], "context_tokens": 14000}})
    elif provider == "lmstudio":
        profile = ModelProfile("lmstudio", text_tool_calls=True, budgets=LOCAL_BUDGETS,
                               review_seconds=LOCAL_REPLY_SECONDS)
    elif provider == "codex":
        # Reasoning models think before answering, and have large windows.
        return ModelProfile("codex", timeout=600,
                            budgets={"chat": {"context_tokens": 32000, "seconds": 900},
                                     "coding": {"context_tokens": 64000, "seconds": 900}})
    else:
        return ModelProfile("default")
    size = model_billions(model)
    if size is not None and size <= SMALL_MODEL_BILLIONS:
        return replace(profile, name=f"{provider}-small", temperature=0.2, instructions=SMALL_MODEL_GUIDANCE,
                       reviews=0,  # A small model's review is slow and mostly wrong, so it would undo good work.
                       confirm_shared_checks=True,
                       extensions=1,  # Local replies are slow, so a long run would hold the machine for hours.
                       tools_allow=SMALL_MODEL_TOOLS)
    return profile


_DURATION = re.compile(r"(?:\d+(?:\.\d+)?(?:ns|us|µs|ms|s|m|h))+|\d+")


def _duration(value: Any) -> bool:
    if type(value) is int:
        return value >= 0
    return isinstance(value, str) and bool(_DURATION.fullmatch(value.strip()))


def _validate(entry: Any, number: int) -> dict[str, Any]:
    where = f"Model profile {number}"
    if not isinstance(entry, dict) or not isinstance(entry.get("provider"), str) or not isinstance(
            entry.get("model", "*"), str):
        raise ValueError(f"{where} needs a provider and an optional model pattern")
    unknown = set(entry) - FIELDS - {"provider", "model", "name"}
    if unknown:
        raise ValueError(f"{where} has unknown settings: {', '.join(sorted(unknown))}")
    for key in ("timeout", "first_token_timeout", "idle_timeout", "context_tokens", "output_tokens", "review_seconds"):
        if key in entry and (type(entry[key]) is not int or entry[key] < 1):
            raise ValueError(f"{where}: {key} must be a positive integer")
    if "temperature" in entry and (type(entry["temperature"]) not in (int, float) or not 0 <= entry["temperature"] <= 2):
        raise ValueError(f"{where}: temperature must be between 0 and 2")
    if "keep_alive" in entry and not _duration(entry["keep_alive"]):
        raise ValueError(f"{where}: keep_alive must be a duration such as \"30m\" or a non-negative number of seconds")
    if "idle_timeout" in entry and "timeout" in entry and entry["idle_timeout"] > entry["timeout"]:
        raise ValueError(f"{where}: idle_timeout must not be longer than timeout")
    if "first_token_timeout" in entry and "timeout" in entry and entry["first_token_timeout"] > entry["timeout"]:
        raise ValueError(f"{where}: first_token_timeout must not be longer than timeout")
    for key in ("text_tool_calls", "confirm_shared_checks"):
        if key in entry and type(entry[key]) is not bool:
            raise ValueError(f"{where}: {key} must be true or false")
    if "stop_nudges" in entry and (type(entry["stop_nudges"]) is not int or entry["stop_nudges"] < 0):
        raise ValueError(f"{where}: stop_nudges must be a non-negative integer")
    if "reviews" in entry and (type(entry["reviews"]) is not int or not 0 <= entry["reviews"] <= 5):
        raise ValueError(f"{where}: reviews must be an integer from 0 to 5")
    if "extensions" in entry and (type(entry["extensions"]) is not int or not 0 <= entry["extensions"] <= 5):
        raise ValueError(f"{where}: extensions must be an integer from 0 to 5")
    if "instructions" in entry and not isinstance(entry["instructions"], str):
        raise ValueError(f"{where}: instructions must be text")
    if "tools_allow" in entry and entry["tools_allow"] is not None:
        names = entry["tools_allow"]
        if not (isinstance(names, list) and names and all(isinstance(n, str) and n for n in names)):
            raise ValueError(f"{where}: tools_allow must be null or a non-empty list of tool names")
        unknown_tools = sorted(set(names) - KNOWN_TOOLS)
        if unknown_tools:
            raise ValueError(f"{where}: tools_allow has unknown tools: {', '.join(unknown_tools)}")
    budgets = entry.get("budgets", {})
    if not isinstance(budgets, dict) or set(budgets) - MODES or not all(isinstance(v, dict) for v in budgets.values()):
        raise ValueError(f"{where}: budgets maps chat or coding to budget values")
    from .ledger import budgets_for
    for mode, values in budgets.items():
        budgets_for(mode, values)  # Same names and limits as a run's own budgets.
    return entry


def load_overrides(env: Mapping[str, str]) -> list[dict[str, Any]]:
    path = env.get("HORIZON_MODEL_PROFILES", "").strip()
    if not path:
        return []
    try:
        entries = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read HORIZON_MODEL_PROFILES: {exc}") from None
    if not isinstance(entries, list):
        raise ValueError("HORIZON_MODEL_PROFILES must contain a JSON list")
    return [_validate(entry, number) for number, entry in enumerate(entries, 1)]


def resolve_profile(provider: str, model: str, env: Mapping[str, str] | None = None) -> ModelProfile:
    """The built-in profile for this model, with the first matching user entry applied over it."""
    profile = _builtin(provider, model or "")
    for entry in load_overrides(env or {}):
        if entry["provider"] == provider and fnmatch.fnmatchcase(model or "", entry.get("model", "*")):
            settings = {key: entry[key] for key in FIELDS if key in entry}
            if isinstance(settings.get("keep_alive"), str):
                settings["keep_alive"] = settings["keep_alive"].strip()
            if isinstance(settings.get("tools_allow"), list):
                settings["tools_allow"] = tuple(settings["tools_allow"])
            if "budgets" in entry:  # Merged by mode and budget, so one override keeps the other defaults.
                settings["budgets"] = {mode: {**profile.budgets.get(mode, {}), **entry["budgets"].get(mode, {})}
                                       for mode in {*profile.budgets, *entry["budgets"]}}
            merged = replace(profile, name=entry.get("name", f"custom:{provider}:{entry.get('model', '*')}"), **settings)
            if merged.idle_timeout and merged.timeout and merged.idle_timeout > merged.timeout:
                raise ValueError("Model profile: idle_timeout must not be longer than timeout")
            return merged
    return profile
