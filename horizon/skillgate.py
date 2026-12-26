"""Skill test: a candidate is offered for approval only if it measurably helps and breaks nothing.

The same eval tasks run without and with the skill. Passing never activates a skill: it records "passed" and
the skill waits as a draft until the owner approves it.

Work is ordered to fail fast. Tasks the model already passes every time cannot show a gain, so the tasks with
room to improve run first, and the test stops as soon as the skill can no longer pass. It never stops early to
accept, so stopping does not make a lucky pass more likely.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import math
from fractions import Fraction
from pathlib import Path
from typing import Any

from .store import skill_hash
from .evaluation import _median, _profile, _tasks_hash, compare, evaluate, parse_target, select_tasks, validate_suite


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
# A task counts as worse when it loses this many passes (or every attempt, with fewer repeats). Smaller drops
# are within noise for a flaky task; they are listed on the result for the owner to see.
REGRESSION_PASSES = 2
# The gain must be unlikely to be luck: the chance that a useless skill does at least this well.
MAX_LUCK = 0.05
# Attempts lost to a provider outage or timeout are not the skill's fault, so the task is run again.
INFRA_TRIES = 3
INFRA_RETRY_SECONDS = 30
_COUNTS = ("attempts", "graded_attempts", "graded_pass", "completed", "false_completions", "grading_errors",
           "infra_failures")


def luck(before: dict[str, Any], after: dict[str, Any]) -> Fraction:
    """The chance that a skill that changes nothing passes at least as many attempts as ``after`` did.

    An exact one-sided test, stratified by task: within each task the observed passes are dealt at random
    between the two runs. Only tasks in both are used.
    """
    chances, observed = {0: Fraction(1)}, 0
    for task in after:
        if task not in before:
            continue
        old, new = before[task]["graded_attempts"], after[task]["graded_attempts"]
        passes = before[task]["graded_pass"] + after[task]["graded_pass"]
        observed += after[task]["graded_pass"]
        deals = math.comb(old + new, passes)
        combined: dict[int, Fraction] = {}
        for count in range(max(0, passes - old), min(new, passes) + 1):
            share = Fraction(math.comb(new, count) * math.comb(old, passes - count), deals)
            for total, chance in chances.items():
                combined[total + count] = combined.get(total + count, Fraction(0)) + chance * share
        chances = combined
    return sum((chance for total, chance in chances.items() if total >= observed), Fraction(0))


def check_min_gain(min_gain: Any) -> float:
    if isinstance(min_gain, bool) or not isinstance(min_gain, (int, float)) or not math.isfinite(min_gain) \
            or not 0 <= min_gain < 1:
        raise ValueError("min_gain must be a finite number with 0 <= min_gain < 1")
    return float(min_gain)


def decide(comparison: dict[str, Any], target: str, *, min_gain: float = 0.0, max_regressions: int = 0,
           passes_gained: int | None = None, min_extra_passes: int = 0, chance: Fraction | None = None,
           max_luck: float = 1.0) -> tuple[bool, str]:
    """The gate rule. Pass only if the pass rate rises by MORE than ``min_gain``, the candidate passes at
    least ``min_extra_passes`` more graded attempts than the baseline, at most ``max_regressions``
    tasks got worse (default none), and the ``chance`` that the gain is luck is at most ``max_luck``."""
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
    if chance is not None and chance > Fraction(str(max_luck)):
        return False, (f"pass rate {row['pass_rate_before']} -> {row['pass_rate_after']} could be luck "
                       f"({float(chance):.0%} chance; at most {max_luck:.0%} is allowed)")
    return True, f"pass rate {row['pass_rate_before']} -> {row['pass_rate_after']}, {len(row['regressed'])} regressed"


def _summary(report: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((row for row in report.get("summary", []) if f"{row.get('provider')}:{row.get('model')}" == name), None)


def check_baseline(baseline: Any, name: str, task_names: list[str], repeat: int, settings: dict[str, Any],
                   tasks_hash: str) -> None:
    """A cached baseline only counts if it measured the same thing: target, tasks, repeat and settings, and
    no candidate (extra) skill."""
    problems = []
    if not isinstance(baseline, dict) or _summary(baseline, name) is None:
        problems.append(f"it has no results for {name}")
    elif set(_summary(baseline, name).get("by_task") or {}) != set(task_names):
        problems.append("its per-task results do not match this gate's task set")
    else:
        if baseline.get("repeat") != repeat:
            problems.append(f"it used repeat={baseline.get('repeat')}, not {repeat}")
        if set(baseline.get("tasks", [])) != set(task_names):
            problems.append("its task set differs from this gate's tasks")
        elif not baseline.get("tasks_hash"):
            problems.append("it does not record what its tasks contained; run the baseline again")
        elif baseline["tasks_hash"] != tasks_hash:
            problems.append("its tasks have the same names but different contents")
        if baseline.get("extra_skills"):
            problems.append("it was run with extra skills; the baseline must run without the candidate")
        for key, value in settings.items():
            if baseline.get(key) is not value:
                problems.append(f"its {key} setting ({baseline.get(key)!r}) differs from the with-skill run ({value!r})")
    if problems:
        raise ValueError("Baseline is not comparable: " + "; ".join(problems))


def combine(reports: list[dict[str, Any]], name: str) -> dict[str, Any]:
    """One report from runs of ``name`` over different tasks, with totals recomputed from the per-task rows."""
    by_task: dict[str, Any] = {}
    attempts: list[dict[str, Any]] = []
    for report in reports:
        by_task.update(_summary(report, name)["by_task"])
        attempts += report.get("attempts", [])
    rows = list(by_task.values())
    exposed = [row["candidate_exposed"] for row in rows if row.get("candidate_exposed") is not None]
    provider, model = parse_target(name)
    return {"suite": reports[0].get("suite"), "finished_at": reports[-1].get("finished_at"),
            "horizon_revision": reports[-1].get("horizon_revision"), "tasks": list(by_task),
            "summary": [{"provider": provider, "model": model,
                         **{key: sum(row.get(key) or 0 for row in rows) for key in _COUNTS},
                         "candidate_exposed": sum(exposed) if exposed else None,
                         "median_seconds": _median([item["seconds"] for item in attempts if "seconds" in item]),
                         "median_tokens": _median([item["tokens"] for item in attempts if item.get("tokens")]),
                         "by_task": by_task}]}


def suite_key(suite: dict[str, Any], target: str, repeat: int) -> str:
    """Identifies what a skill was tested on, so an inconclusive skill is retried when the tasks change."""
    return hashlib.sha256(json.dumps([suite["tasks"], target, repeat], sort_keys=True).encode()).hexdigest()


def _harness(package: Path = Path(__file__).resolve().parent) -> str:
    """Identifies the Python code that runs a test. An app, web or docs commit leaves it, and saved results, alone."""
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        digest.update(json.dumps([path.relative_to(package).as_posix(), path.read_text(encoding="utf-8")]).encode())
    return digest.hexdigest()


class _Measure:
    """Runs tasks in small groups and remembers each finished task on disk, so a stopped test resumes and
    every skill after the first reuses the without-skill results."""

    def __init__(self, suite, name, repeat, jobs, registry, cache_dir, ready, profile):
        self.suite, self.name, self.repeat, self.jobs = suite, name, repeat, jobs
        self.registry, self.ready = registry, ready
        self.cache = Path(cache_dir) if cache_dir else None
        self.identity = [_harness(), name, repeat, profile]
        # Enough tasks at once to keep every job busy, and no more, so there are many points to stop at.
        self.size = max(1, math.ceil(jobs / repeat))

    def groups(self, tasks):
        return [tasks[start:start + self.size] for start in range(0, len(tasks), self.size)]

    def _file(self, task, skill):
        identity = json.dumps([self.identity, task, skill], sort_keys=True)
        return self.cache / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"

    def _cached(self, task, skill):
        if not self.cache:
            return None
        try:
            return json.loads(self._file(task, skill).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _save(self, task, skill, report):
        row = _summary(report, self.name)["by_task"][task["name"]]
        if not self.cache or row.get("infra_failures") or row.get("graded_attempts") != self.repeat:
            return
        saved = {**{key: report.get(key) for key in ("suite", "finished_at", "horizon_revision")},
                 "attempts": [item for item in report.get("attempts", []) if item.get("task") == task["name"]],
                 "summary": [{**{key: _summary(report, self.name)[key] for key in ("provider", "model")},
                              "by_task": {task["name"]: row}}]}
        self.cache.mkdir(parents=True, exist_ok=True)
        path = self._file(task, skill)
        partial = path.with_suffix(".tmp")
        partial.write_text(json.dumps(saved), encoding="utf-8")
        partial.replace(path)

    async def run(self, tasks, skill=None) -> list[dict[str, Any]]:
        reports, missing = [], []
        for task in tasks:
            cached = self._cached(task, skill)
            reports.append(cached) if cached else missing.append(task)
        for attempt in range(INFRA_TRIES):
            if not missing:
                break
            if attempt:
                await asyncio.sleep(INFRA_RETRY_SECONDS)
            report = await evaluate({**self.suite, "tasks": missing}, [self.name], registry=self.registry,
                                    repeat=self.repeat, jobs=self.jobs, ready=self.ready,
                                    **({"extra_skills": [skill]} if skill else {}))
            rows = _summary(report, self.name)["by_task"]
            last = attempt == INFRA_TRIES - 1
            done = [task for task in missing if last or not rows[task["name"]].get("infra_failures")]
            if done:
                names = {task["name"] for task in done}
                row = _summary(report, self.name)
                reports.append({**report, "attempts": [item for item in report.get("attempts", [])
                                                       if item.get("task") in names],
                                "summary": [{**row, "by_task": {name: rows[name] for name in names}}]})
                for task in done:
                    self._save(task, skill, report)
            missing = [task for task in missing if task not in done]
        return reports


async def gate_skill(store: Any, skill_id: str, suite, target: str, *, tags=("easy",), repeat: int = DEFAULT_REPEAT,
                     jobs: int = 1, registry=None, baseline: str | Path | dict | None = None, min_gain: float = 0.0,
                     max_regressions: int = 0, min_extra_passes: int = MIN_EXTRA_PASSES, max_luck: float = MAX_LUCK,
                     provider_timeout=None, cache_dir: str | Path | None = None, ready=None) -> dict[str, Any]:
    """Evaluate without and with the candidate skill, decide, and persist the decision on the skill.

    The decision is "passed" (the skill waits as a draft for the owner's approval), "rejected", or
    "inconclusive" with a ``cause``: "infra" (an outage), "unused" (the model never loaded the skill) or
    "no_room" (the model already passes too many of these tasks for a gain to show).

    ``baseline`` is an earlier report (dict or JSON path) for the same target, tasks and repeat, run without
    the candidate; it replaces the without-skill run. ``cache_dir`` keeps finished tasks for later tests.
    ``ready`` is awaited before each attempt, so a caller can hold the test while the machine is busy.
    The decision is written only if the skill's text and status are unchanged since the gate started.
    Returns ``{"decision", "reason", "skill", "gate"}``.
    """
    min_gain = check_min_gain(min_gain)
    if type(repeat) is not int or not 1 <= repeat <= 20:
        raise ValueError("repeat must be between 1 and 20")
    if type(jobs) is not int or not 1 <= jobs <= 64:
        raise ValueError("jobs must be between 1 and 64")
    if type(max_regressions) is not int or max_regressions < 0 or type(min_extra_passes) is not int \
            or min_extra_passes < 0:
        raise ValueError("max_regressions and min_extra_passes must be non-negative integers")
    if isinstance(max_luck, bool) or not isinstance(max_luck, (int, float)) or not 0 < max_luck <= 1:
        raise ValueError("max_luck must be a number with 0 < max_luck <= 1")
    skill = find_skill(store, skill_id)
    if skill is None:
        raise ValueError(f"Skill not found: {skill_id}")
    if skill["status"] == "active":
        raise ValueError("Skill is already active; pause it before re-gating")
    started_hash, started_status = skill_hash(skill), skill["status"]
    provider, model = parse_target(target)
    name = f"{provider}:{model}"
    suite = select_tasks(validate_suite(suite), tags=list(tags or ()) or None)
    tasks = {task["name"]: task for task in suite["tasks"]}
    if isinstance(baseline, (str, Path)):
        baseline = json.loads(Path(baseline).read_text(encoding="utf-8"))
    if baseline is not None:
        check_baseline(baseline, name, list(tasks), repeat, {"skills": True, "memories": True},
                       _tasks_hash(suite["tasks"]))
    candidate = {"name": skill["title"], "description": skill["description"], "instructions": skill["instructions"]}
    full = {"graded_attempts": repeat, "graded_pass": repeat}

    def check_unchanged():
        current = store.get_skill(skill["id"])
        if current is None or skill_hash(current) != started_hash or current["status"] != started_status:
            raise ValueError("The skill was edited or its status changed while the gate ran; "
                             "nothing was recorded. Run the gate again.")

    def problem(report, label):
        """Why these results cannot be judged: (decision, cause, reason), or None."""
        row = _summary(report, name)
        if row.get("infra_failures"):
            return "inconclusive", "infra", (
                f"inconclusive: infrastructure failures (provider outage, timeout or harness error) in the {label} "
                "run; they are not model failures, so nothing was decided")
        if row["graded_attempts"] != repeat * len(row["by_task"]):
            return "rejected", None, (f"the {label} run did not grade all {repeat * len(row['by_task'])} attempts "
                                      f"({len(row['by_task'])} tasks x {repeat}); ungraded attempts are not ignored")
        return None

    def judge(before, after):
        """Apply the rule to per-task rows; (passes, reason, facts)."""
        margin = min(REGRESSION_PASSES, repeat)
        lost = {task: before[task]["graded_pass"] - after[task]["graded_pass"] for task in after}
        passed = [sum(rows[task]["graded_pass"] for task in after) for rows in (before, after)]
        total, chance = repeat * len(after), luck(before, after)
        rates = [round(count / total, 3) for count in passed]
        facts = {"passes_gained": passed[1] - passed[0], "luck": float(chance),
                 "regressed": [task for task in after if lost[task] >= margin],
                 "slipped": [task for task in after if 0 < lost[task] < margin]}
        row = {"model": name, "change": rates[1] - rates[0], "raw_before": (passed[0], total),
               "raw_after": (passed[1], total), "pass_rate_before": rates[0], "pass_rate_after": rates[1],
               "regressed": facts["regressed"]}
        return *decide({"models": [row]}, name, min_gain=min_gain, max_regressions=max_regressions,
                       passes_gained=facts["passes_gained"], min_extra_passes=min_extra_passes,
                       chance=chance, max_luck=max_luck), facts

    own_registry = registry is None
    if own_registry:
        from .providers import ProviderRegistry
        registry = ProviderRegistry(**({"timeout": provider_timeout} if provider_timeout else {}))
    decision, cause, reason = "rejected", None, ""
    base_report = skill_report = None
    facts: dict[str, Any] = {"passes_gained": None, "luck": None, "regressed": [], "slipped": []}
    try:
        measure = _Measure(suite, name, repeat, jobs, registry, cache_dir, ready,
                           await _profile(registry, provider, model, identity=True) if cache_dir else None)
        found = None
        base_parts: list[dict[str, Any]] = [] if baseline is None else [baseline]
        for group in [] if baseline is not None else measure.groups(list(tasks.values())):
            check_unchanged()
            base_parts += await measure.run(group)
            found = problem(combine(base_parts, name), "baseline")
            if found:
                break
        base_report = combine(base_parts, name)
        found = found or problem(base_report, "baseline")
        if found is None:
            before = _summary(base_report, name)["by_task"]
            room = [task for task in tasks if before[task]["graded_pass"] < repeat]
            # Tasks that can improve first; the rest only show whether the skill breaks something.
            order = sorted(tasks, key=lambda task: before[task]["graded_pass"])
            already = sum(row["graded_pass"] for row in before.values())
            if not judge(before, {task: full for task in tasks})[0]:
                found = ("inconclusive", "no_room", (
                    f"inconclusive: the model already passes {already} of {repeat * len(tasks)} attempts without the "
                    "skill, so these tasks leave no room to show a gain; harder tasks are needed"))
            skill_parts: list[dict[str, Any]] = []
            for group in [] if found else measure.groups([tasks[task] for task in order]):
                check_unchanged()
                skill_parts += await measure.run(group, candidate)
                skill_report = combine(skill_parts, name)
                found = problem(skill_report, "with-skill")
                if found:
                    break
                row = _summary(skill_report, name)
                after = row["by_task"]
                complete = len(after) == len(tasks)
                possible, why, _ = judge(before, {**{task: full for task in tasks}, **after})
                exposed = row.get("candidate_exposed") or 0
                unused = exposed < max(1, min_extra_passes)
                _, _, facts = judge(before, after)
                if unused and (complete or not possible or all(task in after for task in room)):
                    seen = (f"the model loaded the candidate skill in only {exposed} attempt(s)" if exposed else
                            "the model never saw the candidate skill (it was not loaded in any attempt)")
                    found = "inconclusive", "unused", f"inconclusive: {seen}, so the result says nothing about it"
                elif complete:
                    # Tasks that never loaded the skill say nothing about its rules, so the owner sees where it was used.
                    used = [task for task in tasks if after[task].get("candidate_exposed")]
                    # Only passes with the skill beyond what the model manages without it can be the skill's doing.
                    helped = sum(min(after[task]["graded_pass"] - before[task]["graded_pass"],
                                     max(0, (after[task].get("candidate_passes") or 0) - before[task]["graded_pass"]))
                                 for task in used)
                    if possible and helped < max(1, min_extra_passes):
                        found = "inconclusive", "unused", (
                            "inconclusive: the gain came from attempts in which the model never loaded the skill, "
                            "so the skill did not cause it")
                        break
                    if possible and len(used) < len(tasks):
                        why += f"; the model used it only on {', '.join(used)}"
                    found = ("passed" if possible else "rejected"), None, why
                elif not possible:
                    found = "rejected", None, (
                        f"{len(facts['regressed'])} task(s) regressed: {', '.join(facts['regressed'])}"
                        if len(facts["regressed"]) > max_regressions else
                        f"no clear gain: {facts['passes_gained']:+d} passing attempt(s) after {len(after)} of "
                        f"{len(tasks)} tasks, and the tasks left cannot make up the difference")
                if found:
                    break
        decision, cause, reason = found
    finally:
        if own_registry:
            await registry.codex.close()
    comparison = None
    if skill_report is not None:
        comparison = next(iter(compare(base_report, skill_report)["models"]), None)
    try:
        previous = json.loads(skill["gate"]) if skill.get("gate") else {}
    except ValueError:
        previous = {}
    key = suite_key(suite, name, repeat)
    again = isinstance(previous, dict) and previous.get("cause") == cause and previous.get("test_key") == key \
        and previous.get("skill_hash") == started_hash
    gate = {"decision": decision, "cause": cause, "reason": reason, "target": name, "suite": suite.get("name", "custom"),
            "skill_hash": started_hash, "test_key": key, "tries": (previous.get("tries") or 1) + 1 if again else 1,
            "tags": list(tags or ()), "repeat": repeat, "min_gain": min_gain,
            "max_regressions": max_regressions, "min_extra_passes": min_extra_passes, "max_luck": max_luck,
            "expected_attempts": len(tasks) * repeat, **facts,
            "rule": "pass iff every attempt is graded, pass_rate gain > min_gain, the candidate passes at least "
                    "min_extra_passes more attempts than the baseline, tasks that lost "
                    f"{min(REGRESSION_PASSES, repeat)}+ passes <= max_regressions, and luck <= max_luck",
            "comparison": comparison,
            "baseline_summary": _summary(base_report, name),
            "with_skill_summary": _summary(skill_report, name) if skill_report else None,
            "decided_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    # A pass is a recommendation: the skill goes (back) to draft and only the owner can activate it.
    status = {"passed": "draft", "rejected": "rejected"}.get(decision, started_status)
    updated = store.set_skill_gate(skill["id"], status, gate, expect_hash=started_hash, expect_status=started_status)
    return {"decision": decision, "reason": reason, "skill": updated, "gate": gate}
