"""Eval gate for skills: a candidate is kept only if it measurably helps and breaks nothing."""

from __future__ import annotations

import datetime
import json
import math
from fractions import Fraction
from pathlib import Path
from typing import Any

from .store import skill_hash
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


DEFAULT_REPEAT = 5
# Noise margin: with a handful of repeats one lucky pass is common, so the candidate must also win at least
# this many more graded attempts than the baseline, on top of a pass-rate gain above ``min_gain``.
MIN_EXTRA_PASSES = 2


def check_min_gain(min_gain: Any) -> float:
    if isinstance(min_gain, bool) or not isinstance(min_gain, (int, float)) or not math.isfinite(min_gain) \
            or not 0 <= min_gain < 1:
        raise ValueError("min_gain must be a finite number with 0 <= min_gain < 1")
    return float(min_gain)


def decide(comparison: dict[str, Any], target: str, *, min_gain: float = 0.0, max_regressions: int = 0,
           passes_gained: int | None = None, min_extra_passes: int = 0) -> tuple[bool, str]:
    """The gate rule. Activate only if the pass rate rises by MORE than ``min_gain``, the candidate passes at
    least ``min_extra_passes`` more graded attempts than the baseline, and at most ``max_regressions``
    tasks got worse (default none)."""
    row = next((item for item in comparison["models"] if item["model"] == target), None)
    if row is None or row["change"] is None or row.get("comparable") is False:
        return False, "no comparable graded results for the target"
    # Decide from the raw counts, not the rounded rates the report shows.
    before, after = row.get("raw_before"), row.get("raw_after")
    if before and after and before[1] and after[1]:
        gain = Fraction(after[0], after[1]) - Fraction(before[0], before[1])
        exceeds = gain > Fraction(str(min_gain))
    else:
        exceeds = row["change"] > min_gain
    if not exceeds:
        return False, f"pass rate {row['pass_rate_before']} -> {row['pass_rate_after']} is not above the required gain {min_gain}"
    if passes_gained is not None and passes_gained < min_extra_passes:
        return False, (f"only {passes_gained} more passing attempt(s) than the baseline; "
                       f"at least {min_extra_passes} are required to rule out noise")
    if len(row["regressed"]) > max_regressions:
        return False, f"{len(row['regressed'])} task(s) regressed: {', '.join(row['regressed'])}"
    return True, f"pass rate {row['pass_rate_before']} -> {row['pass_rate_after']}, {len(row['regressed'])} regressed"


def _summary(report: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((row for row in report.get("summary", []) if f"{row.get('provider')}:{row.get('model')}" == name), None)


def check_baseline(baseline: Any, name: str, task_names: list[str], repeat: int, settings: dict[str, Any]) -> None:
    """A cached baseline only counts if it measured the same thing: target, tasks, repeat and settings, and
    no candidate (extra) skill."""
    problems = []
    if not isinstance(baseline, dict) or _summary(baseline, name) is None:
        problems.append(f"it has no results for {name}")
    else:
        if baseline.get("repeat") != repeat:
            problems.append(f"it used repeat={baseline.get('repeat')}, not {repeat}")
        if set(baseline.get("tasks", [])) != set(task_names):
            problems.append("its task set differs from this gate's tasks")
        if baseline.get("extra_skills"):
            problems.append("it was run with extra skills; the baseline must run without the candidate")
        for key, value in settings.items():
            if baseline.get(key) is not value:
                problems.append(f"its {key} setting ({baseline.get(key)!r}) differs from the with-skill run ({value!r})")
    if problems:
        raise ValueError("Baseline is not comparable: " + "; ".join(problems))


async def gate_skill(store: Any, skill_id: str, suite, target: str, *, tags=("easy",), repeat: int = DEFAULT_REPEAT,
                     jobs: int = 1, registry=None, baseline: str | Path | dict | None = None, min_gain: float = 0.0,
                     max_regressions: int = 0, min_extra_passes: int = MIN_EXTRA_PASSES,
                     provider_timeout=None) -> dict[str, Any]:
    """Evaluate without and with the candidate skill, decide, and persist the decision on the skill.

    ``baseline`` is an earlier report (dict or JSON path) for the same target, tasks and repeat, run without
    the candidate; it replaces the without-skill run. Attempts that could not be graded make the gate reject
    (they never silently drop out of the pass rate). The decision is written only if the skill's text and
    status are unchanged since the gate started. Returns ``{"decision", "reason", "skill", "gate"}``.
    """
    min_gain = check_min_gain(min_gain)
    if type(repeat) is not int or not 1 <= repeat <= 20:
        raise ValueError("repeat must be between 1 and 20")
    if type(max_regressions) is not int or max_regressions < 0 or type(min_extra_passes) is not int \
            or min_extra_passes < 0:
        raise ValueError("max_regressions and min_extra_passes must be non-negative integers")
    skill = find_skill(store, skill_id)
    if skill is None:
        raise ValueError(f"Skill not found: {skill_id}")
    if skill["status"] == "active":
        raise ValueError("Skill is already active; pause it before re-gating")
    started_hash, started_status = skill_hash(skill), skill["status"]
    provider, model = parse_target(target)
    name = f"{provider}:{model}"
    suite = select_tasks(validate_suite(suite), tags=list(tags) or None)
    task_names = [task["name"] for task in suite["tasks"]]
    if isinstance(baseline, (str, Path)):
        baseline = json.loads(Path(baseline).read_text(encoding="utf-8"))
    own_registry = registry is None
    if own_registry:
        from .providers import ProviderRegistry
        registry = ProviderRegistry(**({"timeout": provider_timeout} if provider_timeout else {}))
    try:
        options = {"registry": registry, "repeat": repeat, "jobs": jobs}
        if baseline is not None:
            check_baseline(baseline, name, task_names, repeat, {"skills": True, "memories": True})
        else:
            baseline = await evaluate(suite, [name], **options)
        candidate = {"name": skill["title"], "description": skill["description"],
                     "instructions": skill["instructions"]}
        with_skill = await evaluate(suite, [name], extra_skills=[candidate], **options)
    finally:
        if own_registry:
            await registry.codex.close()
    comparison = compare(baseline, with_skill)
    base_row, skill_row = _summary(baseline, name), _summary(with_skill, name)
    expected = len(task_names) * repeat
    incomplete = [label for label, row in (("baseline", base_row), ("with-skill", skill_row))
                  if row is None or row.get("graded_attempts") != expected]
    infra = [label for label, row in (("baseline", base_row), ("with-skill", skill_row))
             if row is not None and row.get("infra_failures")]
    unexposed = skill_row is not None and not skill_row.get("candidate_exposed")
    passes_gained = (skill_row["graded_pass"] - base_row["graded_pass"]) if not incomplete else None
    inconclusive = None
    if infra:
        inconclusive = (f"inconclusive: infrastructure failures (provider outage, timeout or harness error) in the "
                        f"{' and '.join(infra)} run(s); they are not model failures, so nothing was decided")
    elif unexposed:
        inconclusive = ("inconclusive: the model never saw the candidate skill (it was not retrieved or loaded in "
                        "any with-skill attempt), so the result says nothing about it")
    if inconclusive:
        activate, reason = False, inconclusive
    elif incomplete:
        activate, reason = False, (f"the {' and '.join(incomplete)} run(s) did not grade all {expected} attempts "
                                   f"({len(task_names)} tasks x {repeat}); ungraded attempts are not ignored")
    else:
        activate, reason = decide(comparison, name, min_gain=min_gain, max_regressions=max_regressions,
                                  passes_gained=passes_gained, min_extra_passes=min_extra_passes)
    decision = "inconclusive" if inconclusive else "activated" if activate else "rejected"
    gate = {"decision": decision, "reason": reason, "target": name,
            "skill_hash": started_hash, "tags": list(tags), "repeat": repeat, "min_gain": min_gain,
            "max_regressions": max_regressions, "min_extra_passes": min_extra_passes,
            "expected_attempts": expected, "passes_gained": passes_gained,
            "rule": "activate iff every attempt is graded, pass_rate gain > min_gain, the candidate passes at "
                    "least min_extra_passes more attempts than the baseline, and regressed tasks <= max_regressions",
            "comparison": next((row for row in comparison["models"] if row["model"] == name), None),
            "baseline_summary": base_row, "with_skill_summary": skill_row,
            "decided_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    updated = store.set_skill_gate(skill["id"], "active" if activate else started_status if inconclusive else "rejected", gate,
                                   expect_hash=started_hash, expect_status=started_status)
    return {"decision": gate["decision"], "reason": reason, "skill": updated, "gate": gate}
