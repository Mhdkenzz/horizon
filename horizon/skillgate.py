"""Eval gate for skills: a candidate is kept only if it measurably helps and breaks nothing."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

from .evaluation import compare, evaluate, parse_target, select_tasks, validate_suite


def find_skill(store: Any, ident: str) -> dict[str, Any] | None:
    """Look a skill up by id, then by exact (case-insensitive) title."""
    skill = store.get_skill(ident)
    if skill:
        return skill
    matches = [item for item in store.list_skills() if item["title"].casefold() == ident.casefold()]
    if len(matches) > 1:
        raise ValueError(f"{len(matches)} skills are named {ident!r}; use the id")
    return matches[0] if matches else None


def decide(comparison: dict[str, Any], target: str, *, min_gain: float = 0.0, max_regressions: int = 0) -> tuple[bool, str]:
    """The gate rule. Activate only if the pass rate rises by MORE than ``min_gain`` and at most
    ``max_regressions`` tasks got worse (default none)."""
    row = next((item for item in comparison["models"] if item["model"] == target), None)
    if row is None or row["change"] is None:
        return False, "no comparable graded results for the target"
    if row["change"] <= min_gain:
        return False, f"pass rate {row['pass_rate_before']} -> {row['pass_rate_after']} is not above the required gain {min_gain}"
    if len(row["regressed"]) > max_regressions:
        return False, f"{len(row['regressed'])} task(s) regressed: {', '.join(row['regressed'])}"
    return True, f"pass rate {row['pass_rate_before']} -> {row['pass_rate_after']}, {len(row['regressed'])} regressed"


async def gate_skill(store: Any, skill_id: str, suite, target: str, *, tags=("easy",), repeat: int = 3, jobs: int = 1,
                     registry=None, baseline: str | Path | dict | None = None, min_gain: float = 0.0,
                     max_regressions: int = 0, provider_timeout=None) -> dict[str, Any]:
    """Evaluate without and with the candidate skill, decide, and persist the decision on the skill.

    ``baseline`` is an earlier report (dict or JSON path) for the same target, tasks and repeat; it
    replaces the without-skill run. Returns ``{"decision", "reason", "skill", "gate"}``.
    """
    skill = find_skill(store, skill_id)
    if skill is None:
        raise ValueError(f"Skill not found: {skill_id}")
    if skill["status"] == "active":
        raise ValueError("Skill is already active; pause it before re-gating")
    provider, model = parse_target(target)
    name = f"{provider}:{model}"
    suite = select_tasks(validate_suite(suite), tags=list(tags) or None)
    options = {"registry": registry, "repeat": repeat, "jobs": jobs, "provider_timeout": provider_timeout}
    if isinstance(baseline, (str, Path)):
        baseline = json.loads(Path(baseline).read_text(encoding="utf-8"))
    if baseline is None:
        baseline = await evaluate(suite, [name], **options)
    candidate = {"name": skill["title"], "description": skill["description"], "instructions": skill["instructions"]}
    with_skill = await evaluate(suite, [name], extra_skills=[candidate], **options)
    comparison = compare(baseline, with_skill)
    activate, reason = decide(comparison, name, min_gain=min_gain, max_regressions=max_regressions)
    summary = lambda report: next((row for row in report["summary"] if f"{row['provider']}:{row['model']}" == name), None)
    gate = {"decision": "activated" if activate else "rejected", "reason": reason, "target": name,
            "tags": list(tags), "repeat": repeat, "min_gain": min_gain, "max_regressions": max_regressions,
            "rule": "activate iff pass_rate gain > min_gain and regressed tasks <= max_regressions",
            "comparison": next((row for row in comparison["models"] if row["model"] == name), None),
            "baseline_summary": summary(baseline), "with_skill_summary": summary(with_skill),
            "decided_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    updated = store.set_skill_gate(skill["id"], "active" if activate else "rejected", gate)
    return {"decision": gate["decision"], "reason": reason, "skill": updated, "gate": gate}
