"""Headless evaluation of coding runs: the same repository tasks across several models.

Each attempt gets a fresh Git repository, database and worktree, so attempts cannot see each other.
A run's own verdict is reported next to an independent grading check that the model never sees.
The grade command only reports values, as JSON on its last line of output; Horizon compares them with
the task's expected values outside the sandbox, so code under test cannot see or forge what passes.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from .coding import CodingTools, Workspaces, command_args, git, sandbox_profile
from .ledger import Ledger, budgets_for
from .runtime import Runtime
from .store import Store
from .tools import Toolbox

BUILTIN_SUITE = Path(__file__).parent / "evals" / "repair.json"


def load_suite(path=None) -> dict[str, Any]:
    return validate_suite(json.loads(Path(path or BUILTIN_SUITE).read_text(encoding="utf-8")))


def validate_suite(suite) -> dict[str, Any]:
    if not isinstance(suite, dict) or not isinstance(suite.get("tasks"), list) or not suite["tasks"]:
        raise ValueError("A suite is a JSON object with a nonempty tasks list")
    names = set()
    for task in suite["tasks"]:
        if not isinstance(task, dict) or not isinstance(task.get("name"), str) or task["name"] in names:
            raise ValueError("Each task needs a unique name")
        names.add(task["name"])
        if not isinstance(task.get("files"), dict) or not task["files"] or any(
                not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts
                or any(part.startswith(".git") for part in Path(path).parts)
                or not isinstance(text, str) for path, text in task["files"].items()):
            raise ValueError(f"{task['name']}: files maps relative paths to text, with no Git metadata")
        if not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
            raise ValueError(f"{task['name']}: prompt is required")
        for key in ("verification", "grade", "expect"):
            if key not in task:
                raise ValueError(f"{task['name']}: {key} is required")
        try:
            json.dumps(task["expect"], allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError(f"{task['name']}: expect must be plain JSON, without NaN or infinity") from None
        command_args(task["verification"])
        command_args(task["grade"])
        sandbox_profile(task.get("sandbox"))
        budgets_for("coding", task.get("budgets", {}))
    return suite


def _same_json(left, right) -> bool:
    """Equal as JSON documents: true is not 1 and 1 is not 1.0, unlike Python's ==."""
    try:  # NaN and infinities are not JSON, so a result containing them never matches.
        return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)
    except ValueError:
        return False


def parse_target(value: str) -> tuple[str, str]:
    """Split "provider:model". Model names may contain colons, as Ollama's do."""
    provider, _, model = value.partition(":")
    if not provider or not model:
        raise ValueError("Targets look like provider:model, e.g. ollama:qwen3:4b-instruct")
    return provider, model


def _repository(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(parents=True)
    for relative, text in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    # Horizon's git helper disables hooks and ignores system and global configuration.
    git(directory, "init", "-q")
    git(directory, "add", "-A")
    git(directory, "-c", "user.name=Horizon eval", "-c", "user.email=eval@localhost", "commit", "-qm", "fixture")
    return directory


async def _attempt(task, provider_id, model, registry, root: Path) -> dict[str, Any]:
    started = time.monotonic()
    store = Store(root / "eval.sqlite3")
    ledger = Ledger(store)
    workspaces = Workspaces(store, root / "worktrees")
    runtime = Runtime(store, Toolbox(root / "chat"), registry, workspaces=workspaces)
    repository = workspaces.register(_repository(root / "repo", task["files"]))
    workspace = workspaces.create(repository["id"])
    conversation = store.create_conversation(title=task["name"], mode="coding")["id"]
    config = {"verification": task["verification"], "budgets": task.get("budgets", {}),
              **({"criteria": task["criteria"]} if task.get("criteria") else {}),
              **({"sandbox": sandbox_profile(task["sandbox"])} if task.get("sandbox") else {})}
    record = {"task": task["name"], "provider": provider_id, "model": model}
    try:
        run = runtime.start(conversation, task["prompt"], model=model, mode="coding", provider_id=provider_id,
                            config=config, task_id=workspace["id"])
    except (ValueError, RuntimeError) as exc:
        workspaces.decide(workspace["id"], "discarded")
        return {**record, "status": "not_started", "error": str(exc)[:300], "graded": False,
                "grade_error": "The run could not start"}
    await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
    detail = ledger.detail(run["id"])
    grading = await CodingTools(workspace["path"], task["grade"], 120,
                                sandbox=sandbox_profile(task.get("sandbox"))).execute(
        "run_verification", {"criteria": []})
    # A grade that ran out of time ran: the patch under test hung it, which is a failure, not a harness error.
    grade_ran = grading.get("command_completed") is True or bool(grading.get("timed_out"))
    output = grading.get("stdout_tail") if grading.get("truncated") and "stdout_tail" in grading else grading.get("stdout")
    lines = (output or "").strip().splitlines()
    try:
        reported = json.loads(lines[-1]) if lines else None
        parsed = bool(lines)
    except ValueError:
        reported, parsed = None, False
    events = store.events(run["id"])
    usage = [event["data"].get("usage") for event in events if event["kind"] == "model_step"]
    tokens = sum(int(item.get("total_tokens") or 0) for item in usage if isinstance(item, dict))
    steps = detail["steps"]
    try:
        diff = workspaces.review(workspace["id"])["diff"]
    except ValueError:
        diff = None  # Too large to review; reported, not fatal to the comparison.
    workspaces.decide(workspace["id"], "discarded")
    return {
        **record,
        "status": detail["run"]["status"],
        "error": detail["run"].get("error"),
        "criteria": len(detail["criteria"]),
        "criteria_verified": sum(item["status"] == "verified" for item in detail["criteria"]),
        "graded": grade_ran and grading.get("returncode") == 0 and parsed and _same_json(reported, task["expect"]),
        "grade_error": None if grade_ran else (grading.get("error") or "Grading did not run"),
        "grade_returncode": grading.get("returncode"),
        "model_turns": sum(step["kind"] == "model" for step in steps),
        "tool_calls": sum(step["kind"] == "tool" for step in steps),
        "failed_tool_calls": sum(step["kind"] == "tool" and step["status"] != "succeeded" for step in steps),
        "tokens": tokens or None,
        "diff_lines": None if diff is None else sum(
            line.startswith(("+", "-")) and not line.startswith(("+++", "---")) for line in diff.splitlines()),
        "seconds": round(time.monotonic() - started, 2),
    }


async def evaluate(suite, targets, *, registry=None, repeat=1, workdir=None, provider_timeout=None) -> dict[str, Any]:
    """Run every task against every target ``repeat`` times and summarize the results."""
    if registry is None:
        from .providers import ProviderRegistry
        registry = ProviderRegistry(**({"timeout": provider_timeout} if provider_timeout else {}))
    if not 1 <= repeat <= 20:
        raise ValueError("repeat must be between 1 and 20")
    suite = validate_suite(suite)
    targets = [parse_target(item) if isinstance(item, str) else tuple(item) for item in targets]
    attempts = []
    owner = tempfile.TemporaryDirectory(prefix="horizon-eval-") if workdir is None else None
    base = Path(owner.name if owner else workdir)
    try:
        number = 0
        for provider_id, model in targets:
            for task in suite["tasks"]:
                for _ in range(repeat):
                    number += 1
                    record = {"task": task["name"], "provider": provider_id, "model": model}
                    try:
                        attempts.append(await _attempt(task, provider_id, model, registry, base / f"attempt-{number}"))
                    except Exception as exc:  # One broken attempt must not lose the rest of the comparison.
                        attempts.append({**record, "status": "harness_error", "error": f"{type(exc).__name__}: "
                                         f"{str(exc)[:300]}", "graded": False, "grade_error": "Attempt failed"})
    finally:
        if owner:
            owner.cleanup()
    summary = []
    for provider_id, model in targets:
        mine = [item for item in attempts if (item["provider"], item["model"]) == (provider_id, model)]
        seconds = [item["seconds"] for item in mine if "seconds" in item]
        tokens = [item["tokens"] for item in mine if item.get("tokens")]
        summary.append({
            "provider": provider_id, "model": model, "attempts": len(mine),
            # Attempts the harness could not grade are not counted against the model.
            "graded_attempts": sum(not item.get("grade_error") for item in mine),
            "graded_pass": sum(item["graded"] for item in mine),
            "completed": sum(item["status"] == "completed" for item in mine),
            # A run that claims completion while the hidden grade fails is the failure that matters most.
            "false_completions": sum(item["status"] == "completed" and not item["graded"]
                                     and not item.get("grade_error") for item in mine),
            "grading_errors": sum(bool(item.get("grade_error")) for item in mine),
            "median_seconds": statistics.median(seconds) if seconds else None,
            "median_tokens": statistics.median(tokens) if tokens else None,
        })
    return {"suite": suite.get("name", "custom"),
            "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "summary": summary, "attempts": attempts}


def markdown(report) -> str:
    lines = [f"Suite: {report['suite']}", "",
             "| Model | Graded pass | Run completed | False completions | Not graded | Median s | Median tokens |",
             "|---|---|---|---|---|---|---|"]
    for row in report["summary"]:
        lines.append(f"| {row['provider']}:{row['model']} | {row['graded_pass']}/{row['graded_attempts']} | "
                     f"{row['completed']}/{row['attempts']} | {row['false_completions']} | {row['grading_errors']} | "
                     f"{row['median_seconds'] if row['median_seconds'] is not None else '-'} | "
                     f"{row['median_tokens'] if row['median_tokens'] is not None else '-'} |")
    return "\n".join(lines)
