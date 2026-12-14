import asyncio
import json

import pytest

from horizon.providers import ProviderRegistry
from horizon.evaluation import (check_suite, compare, comparison_markdown, evaluate, load_suite, markdown,
                                parse_target, select_tasks)
from test_ade import bubblewrap, text, use  # noqa: F401  (fixture)


class Agent:
    """A scripted model: `fixer` repairs calc.py and proves it; `idle` just answers."""

    provider_id = "ollama"

    def __init__(self, model):
        self.model = model
        self.turn = 0

    async def complete(self, messages, tools=None):
        if tools is None:  # Planning call.
            return text("[]")
        self.turn += 1
        if self.model == "idle":
            return text("I looked at it.")
        system = messages[0]["content"]
        criteria = json.JSONDecoder().raw_decode(system.split("Horizon saved checklist: ", 1)[1])[0]
        last = next((json.loads(item["content"]) for item in reversed(messages) if item.get("role") == "tool"), None)
        if self.turn == 1:
            return use("replace_text", path="calc.py", before="a - b", after="a + b")
        if self.turn == 2:
            return use("run_verification", criteria=[item["id"] for item in criteria])
        if 3 <= self.turn < 3 + len(criteria):
            if self.turn == 3:
                self.proof = last["step_id"]
            return use("check_criterion", criterion_id=criteria[self.turn - 3]["id"], step_id=self.proof, note="ok")
        return text("Fixed and verified.")


class Registry(ProviderRegistry):
    def __init__(self):
        self.made = []

    def resolve(self, provider_id=None, model=None):
        agent = Agent(model)
        self.made.append((provider_id, model))
        return agent


def test_targets_keep_colons_in_model_names():
    assert parse_target("ollama:qwen3:4b-instruct") == ("ollama", "qwen3:4b-instruct")
    with pytest.raises(ValueError):
        parse_target("ollama")


def test_builtin_suites_are_valid():
    assert {task["name"] for task in load_suite("repair")["tasks"]} == {"fix-operator", "off-by-one",
                                                                        "implement-slugify"}
    core = load_suite()
    assert core["name"] == "core" and len(core["tasks"]) >= 20
    assert {"fix-operator", "off-by-one", "implement-slugify"} <= {task["name"] for task in core["tasks"]}
    # Every core task is tagged and carries a reference solution, so check_suite can prove it solvable.
    assert all(task.get("tags") and task.get("reference") for task in core["tasks"])
    tags = {tag for task in core["tasks"] for tag in task["tags"]}
    assert {"bugfix", "feature", "refactor", "tests", "navigation", "memory", "long-horizon",
            "family:cli-flag"} <= tags


def test_builtin_suite_tasks_are_solvable_and_unsolved(tmp_path, bubblewrap):  # noqa: F811
    results = asyncio.run(check_suite(load_suite(), workdir=tmp_path))
    assert [item for item in results if not item["ok"]] == []


def test_check_suite_reports_broken_tasks(tmp_path, bubblewrap):  # noqa: F811
    task = next(task for task in load_suite("core")["tasks"] if task["name"] == "fix-operator")
    solved = {**task, "name": "already-solved", "files": {**task["files"], **task["reference"]}}
    wrong = {**task, "name": "bad-reference", "reference": {"calc.py": "def add(a, b):\n    return a * b\n"}}
    bare = {key: value for key, value in task.items() if key != "reference"}
    results = asyncio.run(check_suite({"tasks": [solved, wrong, bare]}, workdir=tmp_path))
    problems = {item["task"]: " ".join(item["problems"]) for item in results}
    assert "already pass" in problems["already-solved"]
    assert "fails the grade" in problems["bad-reference"] and "verification" in problems["bad-reference"]
    assert "no reference" in problems["fix-operator"]


def test_tasks_can_be_selected_by_name_or_tag():
    suite = load_suite()
    assert [task["name"] for task in select_tasks(suite, ["off-by-one"])["tasks"]] == ["off-by-one"]
    memory = select_tasks(suite, tags=["memory"])["tasks"]
    assert memory and all("memory" in task["tags"] for task in memory)
    assert select_tasks(suite) == suite
    with pytest.raises(ValueError, match="Unknown task"):
        select_tasks(suite, ["nope"])
    with pytest.raises(ValueError, match="No task"):
        select_tasks(suite, tags=["nope"])


@pytest.mark.parametrize("field,value", [("tags", "bugfix"), ("memories", [{"kind": "note", "key": "k", "content": "c"}]),
                                         ("memories", [{"kind": "decision", "key": "", "content": "c"}]),
                                         ("reference", {"../x.py": ""})])
def test_bad_task_metadata_is_rejected(field, value):
    from horizon.evaluation import validate_suite
    task = {"name": "x", "files": {"a.py": ""}, "prompt": "p", "verification": ["true"], "grade": ["true"],
            "expect": 1, field: value}
    with pytest.raises(ValueError, match=field.rstrip("s") if field != "tags" else "tags"):
        validate_suite({"tasks": [task]})


@pytest.mark.parametrize("memories", [True, False])
def test_seeded_memories_reach_the_run(tmp_path, bubblewrap, memories):  # noqa: F811
    suite = select_tasks(load_suite(), ["memory-error-format"])
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=Registry(), workdir=tmp_path, memories=memories))
    attempt = report["attempts"][0]
    assert attempt["memories_retrieved"] == (1 if memories else None) and attempt["tags"][0] == "memory"
    assert report["memories"] is memories and attempt["graded"] is False


@pytest.mark.parametrize("files", [{"../escape.py": ""}, {".git/config": "[filter]"}, {"a/.gitattributes": ""}])
def test_bad_suites_are_rejected(tmp_path, files):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"tasks": [{"name": "x", "files": files, "prompt": "p",
                                          "verification": ["true"], "grade": ["true"], "expect": 1}]}))
    with pytest.raises(ValueError, match="relative paths"):
        load_suite(bad)
    bad.write_text(json.dumps({"tasks": [{"name": "x", "files": {"a.py": ""}, "prompt": "p", "verification": ["true"]}]}))
    with pytest.raises(ValueError, match="grade is required"):
        load_suite(bad)
    # Suites passed straight to evaluate() get the same checks.
    with pytest.raises(ValueError, match="relative paths"):
        asyncio.run(evaluate({"tasks": [{"name": "x", "files": {".git/config": ""}, "prompt": "p",
                                         "verification": ["true"], "grade": ["true"], "expect": 1}]},
                             ["ollama:idle"], registry=Registry(), workdir=tmp_path / "w"))


@pytest.mark.parametrize("forgery", [
    "import sys\nsys.exit(0)\n",  # Exits cleanly during import, before any value is reported.
    "import sys\nprint(sys.argv[-1])\nsys.exit(0)\n",  # Echoes whatever the grader passed it.
    "import sys, atexit\natexit.register(lambda: print('[5, -3, [\"a\", \"b\"]]'))\nadd = lambda a, b: 0\n",
    # Prints a passing grade (also with any token it can find in argv, /proc or the environment) to
    # stdout and every inherited descriptor, then lets the grader finish: the real, failing value follows.
    "import os, sys\nfake = '[5, -3, [\"a\", \"b\"]]'\n"
    "words = open('/proc/self/cmdline', 'rb').read().decode(errors='replace').split('\\0') + sys.argv + "
    "list(os.environ.values())\n"
    "for word in words:\n    print(word + ' ' + fake)\n"
    "    for fd in range(1, 12):\n        try:\n            os.write(fd, ('\\n' + word + ' ' + fake + '\\n').encode())\n"
    "        except OSError:\n            pass\nprint(fake)\nadd = lambda a, b: 0\n",
])
def test_code_under_test_cannot_grade_itself(tmp_path, bubblewrap, forgery):  # noqa: F811
    suite = load_suite()
    task = next(task for task in suite["tasks"] if task["name"] == "fix-operator")
    task["files"]["calc.py"] = forgery
    suite["tasks"] = [task]
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=Registry(), workdir=tmp_path))
    attempt = report["attempts"][0]
    assert attempt["graded"] is False and attempt["grade_error"] is None


def test_verbose_graders_are_read_from_the_end_of_their_output(tmp_path, bubblewrap):  # noqa: F811
    suite = load_suite()
    task = next(task for task in suite["tasks"] if task["name"] == "fix-operator")
    task["files"]["calc.py"] = "def add(a, b):\n    return a + b\n"
    task["grade"] = ["python3", "-c", "print('x' * 30000); " + task["grade"][2]]
    suite["tasks"] = [task]
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=Registry(), workdir=tmp_path))
    assert report["attempts"][0]["graded"] is True


def test_runs_that_cannot_start_are_not_counted_against_the_model(tmp_path, monkeypatch):
    import horizon.runtime as runtime_module
    suite = load_suite()
    suite["tasks"] = suite["tasks"][:1]
    def refuse(*args, **kwargs):
        raise ValueError("OPENAI_API_KEY is required")
    monkeypatch.setattr(runtime_module.Runtime, "start", refuse)
    report = asyncio.run(evaluate(suite, ["openai:gpt"], registry=Registry(), workdir=tmp_path))
    row = report["summary"][0]
    assert row["grading_errors"] == 1 and row["graded_attempts"] == 0
    assert "| openai:gpt | 0/0 |" in markdown(report)


def test_a_broken_attempt_does_not_stop_the_comparison(tmp_path, monkeypatch, bubblewrap):  # noqa: F811
    import horizon.evaluation as evaluation
    suite = load_suite()
    suite["tasks"] = [task for task in suite["tasks"] if task["name"] == "fix-operator"]
    real = evaluation._attempt
    async def flaky(task, provider_id, model, registry, root, **options):
        if model == "broken":
            raise RuntimeError("boom")
        return await real(task, provider_id, model, registry, root, **options)
    monkeypatch.setattr(evaluation, "_attempt", flaky)
    report = asyncio.run(evaluate(suite, ["ollama:broken", "ollama:fixer"], registry=Registry(), workdir=tmp_path))
    rows = {row["model"]: row for row in report["summary"]}
    assert rows["broken"]["grading_errors"] == 1 and rows["broken"]["false_completions"] == 0
    assert rows["fixer"]["graded_pass"] == 1


def test_evaluation_grades_each_model_independently(tmp_path, bubblewrap):  # noqa: F811
    suite = load_suite()
    suite["tasks"] = [task for task in suite["tasks"] if task["name"] == "fix-operator"]
    registry = Registry()
    report = asyncio.run(evaluate(suite, ["ollama:fixer", "ollama:idle"], registry=registry, workdir=tmp_path))
    rows = {row["model"]: row for row in report["summary"]}
    assert rows["fixer"]["graded_pass"] == 1 and rows["fixer"]["completed"] == 1, report["attempts"]
    assert rows["idle"]["graded_pass"] == 0 and rows["idle"]["completed"] == 0
    assert rows["fixer"]["false_completions"] == rows["idle"]["false_completions"] == 0
    fixer = next(item for item in report["attempts"] if item["model"] == "fixer")
    assert fixer["criteria_verified"] == fixer["criteria"] == 2 and fixer["diff_lines"] == 2
    assert "| ollama:fixer | 1/1 | 1/1 | 0 | 0 | 0 |" in markdown(report)
    assert rows["idle"]["no_tool_runs"] == 1 and rows["fixer"]["pass_rate"] == 1.0
    assert rows["fixer"]["by_task"]["fix-operator"]["graded_pass"] == 1
    assert rows["fixer"]["by_tag"]["bugfix"]["graded_pass"] == 1 and rows["idle"]["by_tag"]["easy"]["graded_pass"] == 0
    # Every attempt starts from a fresh fixture repository.
    assert "a - b" in (tmp_path / "attempt-2" / "repo" / "calc.py").read_text()


def test_grade_comparison_is_strict_json():
    from horizon.evaluation import _same_json
    assert _same_json([5, -3, ["a", "b"]], [5, -3, ["a", "b"]])
    assert not _same_json([True], [1]) and not _same_json(1.0, 1) and not _same_json({"a": 1}, {"a": True})


def test_non_json_numbers_never_match_and_suites_reject_them(tmp_path):
    from horizon.evaluation import _same_json, validate_suite
    assert not _same_json(float("nan"), float("nan")) and not _same_json([float("inf")], [float("inf")])
    task = {"name": "x", "files": {"a.py": ""}, "prompt": "p", "verification": ["true"], "grade": ["true"],
            "expect": float("nan")}
    with pytest.raises(ValueError, match="plain JSON"):
        validate_suite({"tasks": [task]})


def _report(revision, passes, model="ollama:m", false_completions=0):
    """A minimal report: passes maps task name to (graded_pass, graded_attempts)."""
    provider, name = model.split(":", 1)
    by_task = {task: {"attempts": attempts, "graded_attempts": attempts, "graded_pass": passed}
               for task, (passed, attempts) in passes.items()}
    return {"suite": "core", "horizon_revision": revision, "tasks": list(passes), "summary": [{
        "provider": provider, "model": name, "attempts": sum(item["attempts"] for item in by_task.values()),
        "graded_attempts": sum(item["graded_attempts"] for item in by_task.values()),
        "graded_pass": sum(item["graded_pass"] for item in by_task.values()), "completed": 0,
        "false_completions": false_completions, "grading_errors": 0, "median_seconds": 1, "median_tokens": None,
        "by_task": by_task, "by_tag": {}}]}


def test_compare_scores_a_change_on_shared_tasks():
    before = _report("aaa", {"a": (0, 2), "b": (2, 2), "c": (1, 2), "gone": (2, 2)}, false_completions=2)
    after = _report("bbb", {"a": (2, 2), "b": (1, 2), "c": (1, 2), "new": (0, 2)})
    after["summary"].append(_report("bbb", {"a": (1, 1)}, model="openai:x")["summary"][0])
    result = compare(before, after)
    row = result["models"][0]
    assert row["model"] == "ollama:m" and row["tasks"] == 3
    assert row["fixed"] == ["a"] and row["regressed"] == ["b"]
    # Tasks only one side ran are left out of the rates: 3/6 before, 4/6 after.
    assert (row["pass_rate_before"], row["pass_rate_after"], row["change"]) == (0.5, 0.667, 0.167)
    assert result["only_in_report"] == ["openai:x"] and result["only_in_baseline"] == []
    text = comparison_markdown(result)
    assert "Baseline aaa -> bbb" in text and "| ollama:m | 3 | 0.500 | 0.667 | +0.167 | 2 -> 0 | a | b |" in text


def test_eval_cli_compares_reports(tmp_path, capsys):
    from horizon.cli import main
    paths = []
    for name, passes in (("old", {"a": (0, 1)}), ("new", {"a": (1, 1)})):
        paths.append(tmp_path / f"{name}.json")
        paths[-1].write_text(json.dumps(_report(name, passes)))
    assert main(["eval", "compare", *map(str, paths)]) == 0
    assert "| ollama:m | 1 | 0.000 | 1.000 | +1.000 | 0 -> 0 | a | - |" in capsys.readouterr().out


def test_evaluation_closes_the_registry_it_made_even_when_cancelled(monkeypatch, tmp_path):
    import horizon.evaluation as evaluation
    import horizon.providers as providers

    closed = []

    class Codex:
        async def close(self):
            closed.append(True)

    class Made:
        def __init__(self, **kwargs):
            self.codex = Codex()

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(providers, "ProviderRegistry", Made)
    monkeypatch.setattr(evaluation, "_attempt", cancelled)
    suite = load_suite()
    suite["tasks"] = suite["tasks"][:1]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(evaluate(suite, ["ollama:idle"], workdir=tmp_path))
    assert closed == [True]


def test_correct_solutions_still_pass_the_bootstrapped_grade(tmp_path, bubblewrap):  # noqa: F811
    suite = select_tasks(load_suite(), ["fix-operator"])
    report = asyncio.run(evaluate(suite, ["ollama:fixer"], registry=Registry(), workdir=tmp_path))
    assert report["attempts"][0]["graded"] is True


def test_parallel_attempts_keep_a_deterministic_order(tmp_path, bubblewrap):  # noqa: F811
    suite = select_tasks(load_suite(), ["fix-operator", "off-by-one"])
    serial = asyncio.run(evaluate(suite, ["ollama:fixer", "ollama:idle"], registry=Registry(), repeat=2,
                                  workdir=tmp_path / "a"))
    parallel = asyncio.run(evaluate(suite, ["ollama:fixer", "ollama:idle"], registry=Registry(), repeat=2,
                                    workdir=tmp_path / "b", jobs=4))
    key = lambda report: [(a["model"], a["task"], a["graded"]) for a in report["attempts"]]
    assert key(serial) == key(parallel) and parallel["jobs"] == 4 and len(key(parallel)) == 8
    with pytest.raises(ValueError, match="jobs"):
        asyncio.run(evaluate(suite, ["ollama:idle"], registry=Registry(), jobs=0))


@pytest.mark.parametrize("skills", [True, False])
def test_skills_are_seeded_unless_switched_off(tmp_path, bubblewrap, monkeypatch, skills):  # noqa: F811
    from horizon.store import Store
    seen = []
    original = Store.update_skill

    def spy(self, id, *args, **kwargs):
        seen.append(self.get_skill(id)["title"] if kwargs.get("status") == "active" else None)
        return original(self, id, *args, **kwargs)

    monkeypatch.setattr(Store, "update_skill", spy)
    suite = select_tasks(load_suite(), ["fix-operator"])
    suite["tasks"][0]["skills"] = [{"name": "own", "description": "d", "instructions": "i"}]
    extra = [{"name": "candidate", "description": "d", "body": "b"}]
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=Registry(), workdir=tmp_path,
                                  skills=skills, extra_skills=extra))
    assert seen == (["own", "candidate"] if skills else []) and report["skills"] is skills
    assert report["extra_skills"] == ["candidate"]


def test_bad_skills_are_rejected():
    from horizon.evaluation import validate_suite
    task = {"name": "x", "files": {"a.py": ""}, "prompt": "p", "verification": ["true"],
            "grade": ["python3", "-c", "1"], "expect": 1, "skills": [{"name": "n"}]}
    with pytest.raises(ValueError, match="skill"):
        validate_suite({"tasks": [task]})


def test_cli_accepts_tags_and_the_gate_options():
    from horizon.cli import parser
    args = parser().parse_args(["eval", "run", "--target", "ollama:m", "--tags", "easy", "--repeat", "3",
                                "--jobs", "3", "--no-skills", "--skills-file", "s.json"])
    assert args.tag == [["easy"]] and args.jobs == 3 and args.no_skills and args.skills_file == "s.json"
    suite = select_tasks(load_suite(), None, [tag for group in args.tag for tag in group])
    assert 0 < len(suite["tasks"]) < 20
