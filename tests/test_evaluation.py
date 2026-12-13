import asyncio
import json

import pytest

from horizon.providers import ProviderRegistry
from horizon.evaluation import evaluate, load_suite, markdown, parse_target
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


def test_builtin_suite_is_valid():
    suite = load_suite()
    assert {task["name"] for task in suite["tasks"]} == {"fix-operator", "off-by-one", "implement-slugify"}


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
])
def test_code_under_test_cannot_grade_itself(tmp_path, bubblewrap, forgery):  # noqa: F811
    suite = load_suite()
    task = next(task for task in suite["tasks"] if task["name"] == "fix-operator")
    task["files"]["calc.py"] = forgery
    suite["tasks"] = [task]
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=Registry(), workdir=tmp_path))
    attempt = report["attempts"][0]
    # The last forgery only passes by knowing the expected answer, which is the same as solving it.
    assert attempt["graded"] is (forgery.startswith("import sys, atexit")) and attempt["grade_error"] is None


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
    async def flaky(task, provider_id, model, registry, root):
        if model == "broken":
            raise RuntimeError("boom")
        return await real(task, provider_id, model, registry, root)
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
    assert "| ollama:fixer | 1/1 | 1/1 | 0 | 0 |" in markdown(report)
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
