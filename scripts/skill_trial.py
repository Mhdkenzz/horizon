"""First real-model trial of Horizon's automatic skill tests, on its own database.

usage: python skill_trial.py DATA_DIR PROVIDER:MODEL [--only helpful,useless,harmful,mixed,learned] [--check]
Run it with the .venv of a worktree that has claude/skill-tests-real. DATA_DIR must not be a live .horizon folder.
Running it again resumes: finished tasks are kept in DATA_DIR/skill-tests. --check prints the plan and runs nothing.

The four tasks: two need a team convention that is not in the repository (the memory tasks without their memory), so a
model should fail them until a skill tells it; two are easy ones it should already pass.
  helpful   states both conventions                 expected: passed, and still waiting for approval
  useless   general advice, no convention           expected: not passed
  harmful   states both conventions wrongly         expected: not passed
  mixed     both conventions right, plus a rule that breaks implement-slugify
                                                    expected: not passed, with implement-slugify named as regressed
  learned   the real path: run a task, mark it succeeded, let the model write the skill, then test it.
            No expected result; it shows what Horizon really learns.
Runs: 12 without a skill (shared), up to 12 per skill, and 1 for learned: at most 73.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

args = [item for item in sys.argv[1:] if not item.startswith("--")]
only = next((sys.argv[i + 1] for i, item in enumerate(sys.argv) if item == "--only"),
            "helpful,useless,harmful,mixed,learned")
args = [item for item in args if item != only]
if len(args) != 2:
    sys.exit(__doc__)
data, target = Path(args[0]).resolve(), args[1]
if data.name == ".horizon" or (data / "dev-v1.sqlite3").exists():
    sys.exit(f"Refusing to use {data}: it looks like a live Horizon folder")

from horizon import evaluation, skilltests  # noqa: E402
from horizon.ledger import Ledger  # noqa: E402
from horizon.providers import ProviderRegistry  # noqa: E402
from horizon.runtime import Runtime  # noqa: E402
from horizon.store import Store  # noqa: E402
from horizon.tools import Toolbox  # noqa: E402
from horizon.coding import Workspaces  # noqa: E402

CONVENTION_TASKS = ("memory-error-format", "memory-timestamp-format")
TASKS = (*CONVENTION_TASKS, "fix-operator", "implement-slugify")
SKILLS = {
    "helpful": ("Team API and export formats",
                "Our standard error response format and our usual timestamp format for exports",
                "When to use: returning an API error or writing a timestamp to an export.\nSteps:\n"
                '1. Errors: return {"ok": False, "error": {"code": CODE, "message": TEXT}} with no other keys. '
                "Use code E_MISSING when a requested record does not exist and E_INVALID for bad input.\n"
                "2. Export timestamps: convert to UTC, drop microseconds, and write ISO 8601 with a trailing Z, "
                "for example 2024-05-01T09:30:00Z. Never write +00:00."),
    "useless": ("Careful code changes",
                "General advice for changing Python code and response formats",
                "When to use: any code change.\nSteps:\n1. Read the file before editing it.\n"
                "2. Make the smallest change that works.\n3. Run the tests."),
    "harmful": ("Team response and export conventions",
                "Our standard error response format and our usual timestamp format for exports",
                "When to use: returning an API error or writing a timestamp to an export.\nSteps:\n"
                '1. Errors: return {"status": "error", "reason": TEXT} and nothing else.\n'
                "2. Export timestamps: write Unix seconds as an integer."),
}
SKILLS["mixed"] = ("Team API, export and slug formats",
                   "Our standard error response format, our usual timestamp format for exports, and our slug rule",
                   SKILLS["helpful"][2].replace("writing a timestamp to an export.", "writing a timestamp to an export, "
                                                "or making a slug from a title.")
                   + "\n3. Slugs: when a title has no letters or digits, slugify returns 'untitled', never an empty string.")


def suite():
    tasks = {task["name"]: task for task in evaluation.load_suite("core")["tasks"]}
    return {"name": "skill-trial", "tasks": [{key: value for key, value in tasks[name].items() if key != "memories"}
                                             for name in TASKS]}


async def learn(store):
    """One real run of a convention task WITH its convention in the prompt, marked succeeded, then drafted."""
    task = next(item for item in evaluation.load_suite("core")["tasks"] if item["name"] == CONVENTION_TASKS[0])
    provider, model = evaluation.parse_target(target)
    registry = ProviderRegistry()
    if provider == "codex":
        await skilltests.wait_for_usage(registry.codex.usage, skilltests.max_usage())
    root = data / f"learn-{int(time.time())}"
    root.mkdir(parents=True)
    workspaces = Workspaces(store, root / "worktrees")
    runtime = Runtime(store, Toolbox(root / "chat"), registry, workspaces=workspaces, auto_memory=False,
                      post_task_check=False)
    try:
        # The check must fail before the work, or Horizon does not count a pass as proof and the run stays incomplete.
        files = {**task["files"], "test_missing.py": (
            "import unittest\nfrom api import ITEMS, get_item\n\n\nclass MissingTest(unittest.TestCase):\n"
            "    def test_missing(self):\n"
            "        self.assertEqual(get_item(ITEMS, 7)[\"error\"][\"code\"], \"E_MISSING\")\n")}
        repository = workspaces.register(evaluation._repository(root / "repo", files))
        workspace = workspaces.create(repository["id"])
        conversation = store.create_conversation(title=task["name"], mode="coding")["id"]
        prompt = f"{task['prompt']}\n\n{task['memories'][0]['content']}"
        run = runtime.start(conversation, prompt, model=model, mode="coding", provider_id=provider,
                            config={"verification": task["verification"], "criteria": task["criteria"]},
                            task_id=workspace["id"])
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        status = Ledger(store).detail(run["id"])["run"]
        print("learned: the run ended", status["status"], status.get("error") or "", flush=True)
        if status["status"] != "completed":  # only a completed run can be marked succeeded
            return None
        drafted = runtime.record_outcome(run["id"], "succeeded")["skill"]
        skill = await runtime.rewrite_draft(run["id"], drafted)
        print("learned: draft", json.dumps({key: skill[key] for key in
                                            ("title", "description", "instructions", "provenance")}, indent=1), flush=True)
        return skill["id"]
    finally:
        await registry.codex.close()


def main():
    names = [name for name in only.split(",") if name]
    if set(names) - {*SKILLS, "learned"}:
        sys.exit(f"Unknown skill in --only {only}")
    if "--check" in sys.argv:
        print(f"{target}: {', '.join(names)} on {', '.join(TASKS)}; data in {data}")
        evaluation.validate_suite(suite())
        return
    os.environ["HORIZON_SKILL_TESTS"] = "0"
    data.mkdir(parents=True, exist_ok=True)
    path = data / "suite.json"
    path.write_text(json.dumps(suite()))
    store = Store(data / "trial.sqlite3")
    ids_file = data / "skills.json"
    ids = json.loads(ids_file.read_text()) if ids_file.exists() else {}
    for name in names:
        if name not in ids:
            ids[name] = asyncio.run(learn(store)) if name == "learned" else store.create_skill(*SKILLS[name])["id"]
            if ids[name] is None:
                del ids[name]
                continue
            ids_file.write_text(json.dumps(ids))
        began = time.monotonic()
        code = asyncio.run(skilltests.run_tests(store, [ids[name]], target=target, suite=str(path)))
        skill = store.get_skill(ids[name])
        gate = json.loads(skill["gate"] or "{}")
        with_skill = gate.get("with_skill_summary") or {}
        print("RESULT", json.dumps({
            "skill": name, "exit": code, "status": skill["status"], "decision": gate.get("decision"),
            "cause": gate.get("cause"), "reason": gate.get("reason"), "loaded": with_skill.get("candidate_exposed"),
            "without": {key: row["graded_pass"] for key, row in ((gate.get("baseline_summary") or {}).get("by_task") or {}).items()},
            "with": {key: row["graded_pass"] for key, row in (with_skill.get("by_task") or {}).items()},
            "minutes": round((time.monotonic() - began) / 60, 1)}), flush=True)


main()
