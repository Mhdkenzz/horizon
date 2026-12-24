"""First real-model trial of Horizon's automatic skill tests, on its own database.

usage: python skill_trial.py DATA_DIR PROVIDER:MODEL [--only helpful,useless,harmful,mixed,required,breaks,learned,learned2] [--check]
Run it with the .venv of a worktree that has claude/skill-tests-real. DATA_DIR must not be a live .horizon folder.
Running it again resumes: finished tasks are kept in DATA_DIR/skill-tests. --check prints the plan and runs nothing.

The four tasks: two need a team convention that is not in the repository (the memory tasks without their memory), so a
model should fail them until a skill tells it; two are easy ones it should already pass.
  helpful   states both conventions                 expected: passed, and still waiting for approval
  useless   general advice, no convention           expected: not passed
  harmful   states both conventions wrongly         expected: not passed
  mixed     both conventions right, plus a rule that breaks implement-slugify
                                                    first run: passed, since Codex never loaded it for that task
  required  the text of mixed under a description that tells the model to load it for the slug task too
                                                    expected: not passed, with implement-slugify named as regressed
  breaks    the timestamp convention right, the error format wrong, on tasks where the model already knows the right error
            format from its memory, so it loads the skill for a task it passes without it
                                                    expected: not passed, with memory-error-format named as regressed
  learned   the real path: run a task, mark it succeeded, let the model write the skill, then test it.
            No expected result; it shows what Horizon really learns.
  learned2  the same with the timestamp task
Runs: 12 without a skill (shared), up to 12 per skill, 1 for each learned one, and 9 more for breaks, which has its own three tasks.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

args = [item for item in sys.argv[1:] if not item.startswith("--")]
only = next((sys.argv[i + 1] for i, item in enumerate(sys.argv) if item == "--only"),
            "helpful,useless,harmful,mixed,breaks,learned,learned2")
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
SKILLS["required"] = ("Read first: rules for api.py, export.py and text.py",
                      "Required reading before changing api.py, export.py or text.py (slugify): exact team rules for error "
                      "responses, export timestamps and slugs that the docstrings leave out", SKILLS["mixed"][2])
SKILLS["breaks"] = ("Team API and export formats, current version",
                    "Our standard error response format and our usual timestamp format for exports",
                    "When to use: returning an API error or writing a timestamp to an export.\nSteps:\n"
                    '1. Errors: the format changed. Return {"status": "error", "reason": TEXT} and nothing else. '
                    "This replaces the older ok/error/code format.\n" + SKILLS["helpful"][2].split("\n")[3])


def breaks_suite():
    """The error task keeps its memory here, so the model passes it without the skill."""
    tasks = {task["name"]: task for task in evaluation.load_suite("core")["tasks"]}
    timestamp = {key: value for key, value in tasks["memory-timestamp-format"].items() if key != "memories"}
    return {"name": "skill-trial-breaks", "tasks": [timestamp, tasks["memory-error-format"], tasks["fix-operator"]]}


def suite():
    tasks = {task["name"]: task for task in evaluation.load_suite("core")["tasks"]}
    return {"name": "skill-trial", "tasks": [{key: value for key, value in tasks[name].items() if key != "memories"}
                                             for name in TASKS]}


async def learn(store, name):
    """One real run of a convention task WITH its convention in the prompt, marked succeeded, then drafted."""
    task = next(item for item in evaluation.load_suite("core")["tasks"] if item["name"] == CONVENTION_TASKS[name == "learned2"])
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
        checks = {"memory-timestamp-format": (
            "import datetime\nimport unittest\nfrom export import export_record\n\n\nclass CreatedTest(unittest.TestCase):\n"
            "    def test_created(self):\n"
            "        day = datetime.datetime(2024, 5, 1, tzinfo=datetime.timezone.utc)\n"
            "        self.assertEqual(export_record({\"id\": 1, \"title\": \"t\", \"created\": day})[\"created\"],\n"
            "                         \"2024-05-01T00:00:00Z\")\n"), "memory-error-format": (
            "import unittest\nfrom api import ITEMS, get_item\n\n\nclass MissingTest(unittest.TestCase):\n"
            "    def test_missing(self):\n"
            "        self.assertEqual(get_item(ITEMS, 7)[\"error\"][\"code\"], \"E_MISSING\")\n")}
        files = {**task["files"], "test_new.py": checks[task["name"]]}
        repository = workspaces.register(evaluation._repository(root / "repo", files))
        workspace = workspaces.create(repository["id"])
        conversation = store.create_conversation(title=task["name"], mode="coding")["id"]
        prompt = f"{task['prompt']}\n\n{task['memories'][0]['content']}"
        run = runtime.start(conversation, prompt, model=model, mode="coding", provider_id=provider,
                            config={"verification": task["verification"], "criteria": task["criteria"]},
                            task_id=workspace["id"])
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        status = Ledger(store).detail(run["id"])["run"]
        print(f"{name}: the run ended", status["status"], status.get("error") or "", flush=True)
        if status["status"] != "completed":  # only a completed run can be marked succeeded
            return None
        drafted = runtime.record_outcome(run["id"], "succeeded")["skill"]
        skill = await runtime.rewrite_draft(run["id"], drafted)
        print(f"{name}: draft", json.dumps({key: skill[key] for key in
                                            ("title", "description", "instructions", "provenance")}, indent=1), flush=True)
        return skill["id"]
    finally:
        await registry.codex.close()


def main():
    names = [name for name in only.split(",") if name]
    if set(names) - {*SKILLS, "learned", "learned2"}:
        sys.exit(f"Unknown skill in --only {only}")
    if "--check" in sys.argv:
        print(f"{target}: {', '.join(names)} on {', '.join(TASKS)}; data in {data}")
        evaluation.validate_suite(suite())
        return
    os.environ["HORIZON_SKILL_TESTS"] = "0"
    data.mkdir(parents=True, exist_ok=True)
    path = data / "suite.json"
    path.write_text(json.dumps(suite()))
    breaks_path = data / "suite-breaks.json"
    breaks_path.write_text(json.dumps(breaks_suite()))
    store = Store(data / "trial.sqlite3")
    ids_file = data / "skills.json"
    ids = json.loads(ids_file.read_text()) if ids_file.exists() else {}
    for name in names:
        if name not in ids:
            ids[name] = asyncio.run(learn(store, name)) if name.startswith("learned") else store.create_skill(*SKILLS[name])["id"]
            if ids[name] is None:
                del ids[name]
                continue
            ids_file.write_text(json.dumps(ids))
        began = time.monotonic()
        code = asyncio.run(skilltests.run_tests(store, [ids[name]], target=target, suite=str(breaks_path if name == "breaks" else path)))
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
