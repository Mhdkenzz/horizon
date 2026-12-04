"""Skills shipped with Horizon."""
from pathlib import Path

BUILTIN_SKILL_IDS = frozenset({"horizon-cli", "blocker-recovery"})
BLOCKER_RECOVERY_GUIDANCE = (
    "When blocked, inspect tools actually exposed in this run and try only a supported fallback. "
    "Do not assume browser, public web search/fetch, or Slack setup access. If blocked, name the exact "
    "missing capability and failed attempt, report connection/host health as unknown unless a tool provides "
    "health data, and state the owner and action needed to unblock it."
)

CLI_SKILL = {
    "id": "horizon-cli",
    "title": "Horizon CLI",
    "description": "Operate Horizon threads, rooms, runs, agents, models, memory, skills, and coding tasks.",
    "instructions": (Path(__file__).parent / "skills" / "horizon-cli" / "SKILL.md").read_text(encoding="utf-8"),
    "status": "active",
    "builtin": True,
}

BLOCKER_RECOVERY_SKILL = {
    "id": "blocker-recovery",
    "title": "Blocker recovery",
    "description": "Inspect tools exposed in a run, try valid fallbacks, and report missing capabilities with an owner and remediation.",
    "instructions": (Path(__file__).parent / "skills" / "blocker-recovery" / "SKILL.md").read_text(encoding="utf-8"),
    "status": "active",
    "builtin": True,
}
