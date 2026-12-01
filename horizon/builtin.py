"""Skills shipped with Horizon."""
from pathlib import Path

CLI_SKILL = {
    "id": "horizon-cli",
    "title": "Horizon CLI",
    "description": "Operate Horizon threads, rooms, runs, agents, models, memory, skills, and coding tasks.",
    "instructions": (Path(__file__).parent / "skills" / "horizon-cli" / "SKILL.md").read_text(encoding="utf-8"),
    "status": "active",
    "builtin": True,
}
