"""Which agent does a lead's or a thread's work, with which model and effort, and who stands in when it cannot.

A choice is ``{"agent", "model", "effort", "fallback"}``. The agent is Horizon, Claude Code or Hermes. ``fallback`` names
the agent that stands in, or says "auto" (the first other one that can work) or "none" (wait for it). New lead chats and
their threads start with Hermes on GPT 6.2 Sol. What the owner picks instead is remembered per project.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .leadtools import CLAUDE, HERMES
from .store import _now
from .workers import LABELS, program

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_choices (
    scope TEXT PRIMARY KEY, agent TEXT NOT NULL, model TEXT, effort TEXT, fallback TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""

HORIZON = "horizon"
AGENTS = (HERMES, CLAUDE, HORIZON)
AUTO, NONE = "auto", "none"
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # Those that Claude Code and Hermes both know.
OWN = "default"  # The model that the program is set to itself.
HERMES_MODEL = "openai-codex:gpt-6.2-sol"
CLAUDE_MODELS = ("fable", "opus", "sonnet", "haiku")
LEAD_SCOPE = "lead"  # New lead chats. The scope of a project's threads starts with "thread:".
MAX_MODEL_CHARS = 200
_MODEL = re.compile(r"\w[\w.:/@+-]*")


def thread_scope(project: str | None) -> str:
    return f"thread:{project or ''}"


def for_agent(agent: str, *, fallback: str = AUTO) -> dict[str, Any]:
    """An agent with the model and effort it starts with."""
    if agent == HERMES:
        return {"agent": HERMES, "model": os.environ.get("HORIZON_HERMES_MODEL") or HERMES_MODEL, "effort": "high", "fallback": fallback}
    if agent == CLAUDE:
        return {"agent": CLAUDE, "model": os.environ.get("HORIZON_CLAUDE_MODEL") or OWN, "effort": None, "fallback": fallback}
    return {"agent": HORIZON, "model": None, "effort": None, "fallback": fallback}


def checked(data: Any) -> dict[str, Any]:
    """The choice in a request. What it leaves out is what its agent starts with. An effort of None is the program's own default."""
    if not isinstance(data, dict) or data.keys() - {"agent", "model", "effort", "fallback"} or data.get("agent") not in AGENTS:
        raise ValueError("Choose Hermes, Claude Code or Horizon")
    choice = for_agent(data["agent"]) | {key: value for key, value in data.items() if value is not None or key == "effort"}
    model = choice["model"]
    if model is not None and (not isinstance(model, str) or len(model) > MAX_MODEL_CHARS or not _MODEL.fullmatch(model)):
        raise ValueError("Invalid model")
    if choice["agent"] == HERMES and model != OWN and not all(model.partition(":")[::2]):
        raise ValueError("A model of Hermes is written as provider:model")
    if choice["effort"] is not None and (choice["agent"] == HORIZON or choice["effort"] not in EFFORTS):
        raise ValueError("Invalid effort")
    if choice["fallback"] not in (AUTO, NONE, *AGENTS) or choice["fallback"] == choice["agent"]:
        raise ValueError("Invalid fallback")
    return choice


_known: tuple[Any, dict[str, list[str]]] = (None, {})


def hermes_models() -> dict[str, list[str]]:
    """The models Hermes last listed for each provider. Empty when it never did."""
    global _known
    path = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "provider_models_cache.json"
    try:
        stamp = (str(path), path.stat().st_mtime_ns)
        if _known[0] != stamp:
            found = json.loads(path.read_text(encoding="utf-8"))
            _known = (stamp, {name: [model for model in item["models"] if isinstance(model, str)] for name, item in found.items()
                              if ":" not in name and isinstance(item, dict) and isinstance(item.get("models"), list)})
        return _known[1]
    except (OSError, ValueError, AttributeError):
        return {}


def model_name(model: str | None) -> str:
    """A model as people write it: openai-codex:gpt-6.2-sol is GPT 6.2 Sol."""
    if not model or model == OWN:
        return "Its own default"
    name = re.sub(r"(?<=-)(\d+)-(\d{1,2})(?=-|$)", r"\1.\2", model.partition(":")[2] or model).rpartition("/")[2]
    return " ".join("GPT" if part == "gpt" else part[:1].upper() + part[1:] for part in name.split("-"))


def problem(agent: str, model: str | None = None) -> str | None:
    """Why an agent cannot work on this computer, or None."""
    if agent == HORIZON:
        return None
    if program(agent) is None:
        return f"{LABELS[agent]} is not installed on this computer"
    if agent == HERMES and model and model != OWN:
        provider, _, name = model.partition(":")
        listed = hermes_models().get(provider)
        if listed and name not in listed:
            return f"{model_name(model)} is not among the models Hermes has from {provider}"
    return None


def offers() -> dict[str, Any]:
    """What the picker can show for Claude Code and Hermes. Horizon's own models are listed elsewhere."""
    def models(agent):
        first = for_agent(agent)["model"]
        listed = ([f"{provider}:{name}" for provider, names in hermes_models().items() for name in names] if agent == HERMES
                  else list(CLAUDE_MODELS))
        return [{"id": item, "label": model_name(item), "from": item.partition(":")[0] if agent == HERMES and ":" in item else ""}
                for item in dict.fromkeys([first, *listed, OWN])]
    return {agent: {"models": models(agent), "efforts": list(EFFORTS), "start": for_agent(agent)} for agent in (HERMES, CLAUDE)}


class Choices:
    """What the owner picked last, per project."""

    def __init__(self, store: Any):
        self.store = store
        with store._connection() as conn:
            conn.executescript(SCHEMA)

    def all(self) -> dict[str, dict[str, Any]]:
        with self.store._connection() as conn:
            return {row["scope"]: {key: row[key] for key in ("agent", "model", "effort", "fallback")}
                    for row in conn.execute("SELECT * FROM agent_choices")}

    def of(self, scope: str) -> dict[str, Any]:
        return self.all().get(scope) or for_agent(HERMES)

    def remember(self, scope: str, choice: dict[str, Any]) -> None:
        self.store._transaction(lambda conn: conn.execute(
            "INSERT INTO agent_choices VALUES (?,?,?,?,?,?) ON CONFLICT(scope) DO UPDATE SET agent=excluded.agent,"
            "model=excluded.model,effort=excluded.effort,fallback=excluded.fallback,updated_at=excluded.updated_at",
            (scope, choice["agent"], choice["model"], choice["effort"], choice["fallback"], _now())))
