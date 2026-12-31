import asyncio
import json
from pathlib import Path

import pytest

from horizon import evaluation
from horizon.providers import ProviderRegistry
from horizon.evaluation import (check_suite, compare, comparison_markdown, evaluate, load_suite, markdown,
                                parse_target, select_tasks)
from test_ade import bubblewrap, text, use  # noqa: F401  (fixture)

HOLDOUT_WRONG = json.loads((Path(__file__).parent / "holdout_wrong.json").read_text(encoding="utf-8"))


class Agent:
    """A scripted model: `fixer` repairs calc.py and proves it; `idle` just answers."""

    provider_id = "ollama"

    def __init__(self, model):
        self.model = model
        self.turn = 0
        self.prompts = []

    async def complete(self, messages, tools=None):
        if tools is None:  # Planning call.
            return text("[]")
        self.prompts.append("\n".join(item.get("content", "") for item in messages if item.get("role") == "developer"))
        self.turn += 1
        if self.model == "idle":
            return text("I looked at it.")
        system = "\n".join(item["content"] for item in messages if item.get("role") in {"system", "developer"})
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
        self.agents = []

    def resolve(self, provider_id=None, model=None):
        agent = Agent(model)
        self.agents.append(agent)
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


def test_hard_suite_is_separate_from_core():
    hard = load_suite("hard")["tasks"]
    assert len(hard) == 12 and all("hard" in task["tags"] and task.get("reference") for task in hard)
    assert not {task["name"] for task in hard} & {task["name"] for task in load_suite("core")["tasks"]}
    # Named checks, so a report can say what a failed attempt got wrong.
    assert all(isinstance(task["expect"], dict) for task in hard)


def test_hard_tasks_are_solvable_and_their_visible_check_fails_before_any_work(tmp_path, bubblewrap):  # noqa: F811
    results = asyncio.run(check_suite(load_suite("hard"), workdir=tmp_path))
    assert [item for item in results if not item["ok"] or item["check_passes_at_start"] is not False] == []


def test_holdout_suite_is_kept_apart():
    from horizon.skilltests import DEFAULT_SUITES
    holdout = load_suite("holdout")["tasks"]
    assert all("hard" in task["tags"] and task.get("reference") and isinstance(task["expect"], dict) for task in holdout)
    assert not {task["name"] for task in holdout} & {task["name"] for suite in ("core", "hard")
                                                     for task in load_suite(suite)["tasks"]}
    assert "holdout" not in DEFAULT_SUITES
    assert set(HOLDOUT_WRONG) == {task["name"] for task in holdout}


@pytest.mark.parametrize("name", sorted(HOLDOUT_WRONG))
def test_holdout_task_is_solvable_and_its_grade_catches_plausible_mistakes(tmp_path, bubblewrap, name):  # noqa: F811
    from horizon.evaluation import _failed_checks, _grade
    suite = select_tasks(load_suite("holdout"), [name])
    [result] = asyncio.run(check_suite(suite, workdir=tmp_path / "check"))
    assert result["ok"] and result["check_passes_at_start"] is False, result
    [task] = suite["tasks"]
    for label, files in HOLDOUT_WRONG[name].items():
        reported, found, visible = asyncio.run(
            _grade(task, {**task["files"], **task["reference"], **files}, tmp_path / label))
        assert found and visible and _failed_checks(reported, task["expect"]), label


# Solutions that satisfy the visible check but break a promise the repository's docs or docstrings make.
@pytest.mark.parametrize("name,leave_out,missed", [
    ("refund-operation", "payments/report.py", "totals"),
    ("sms-channel", "notify/quiet.py", "night"),
    ("one-cent-off", "billing/statement.py", "statement"),
    ("storage-get-raises", "board/commands.py", "commands"),
])
def test_hard_grades_catch_unfinished_work_and_name_it(tmp_path, bubblewrap, name, leave_out, missed):  # noqa: F811
    from horizon.evaluation import _failed_checks, _grade
    [task] = select_tasks(load_suite("hard"), [name])["tasks"]
    files = {**task["files"], **{path: body for path, body in task["reference"].items() if path != leave_out}}
    reported, found, visible = asyncio.run(_grade(task, files, tmp_path / "repo"))
    assert found and visible and missed in _failed_checks(reported, task["expect"])


@pytest.mark.parametrize("path,before,after,passes", [
    ("tests/test_accounts.py", "    def test_callers", """    def test_old_name(self):
        from accounts import get_usr, users
        self.assertEqual(get_usr(1), get_user(1))
        self.assertIsNone(users.get_usr(99))
        self.assertEqual(get_usr(2)["name"], "Lin")

    def test_callers""", True),
    ("tests/test_accounts.py", "get_user", "get_usr", False),
    ("tests/test_accounts.py", "import get_user\n", "import get_user, get_usr\n", True),
    ("tests/test_accounts.py", "self.assertIsNone(get_user(99))",
     "from accounts import get_usr\n        self.assertIsNone(get_usr(99))", False),
    ("accounts/billing.py", "get_user", "get_usr", False),
    ("accounts/admin.py", "get_user", "get_usr", False),
    ("accounts/users.py", "get_usr = get_user\n", "", False),
    ("accounts/__init__.py", ", get_usr", "", False),
], ids=["alias-also-tested", "tests-not-renamed", "alias-imported", "one-test-lookup-left", "billing-left", "admin-left",
        "no-alias", "alias-not-exported"])
def test_rename_grade_allows_alias_tests_and_catches_leftovers(tmp_path, bubblewrap, path, before,  # noqa: F811
                                                               after, passes):
    from horizon.evaluation import _grade, _same_json
    [task] = select_tasks(load_suite("core"), ["rename-across-modules"])["tasks"]
    files = {**task["files"], **task["reference"]}
    assert before in files[path]
    reported, found, _ = asyncio.run(_grade(task, {**files, path: files[path].replace(before, after)}, tmp_path / "repo"))
    assert (found and _same_json(reported, task["expect"])) is passes


@pytest.mark.parametrize("name", ["core", "repair"])
def test_builtin_suite_tasks_are_solvable_and_unsolved(tmp_path, bubblewrap, name):  # noqa: F811
    results = asyncio.run(check_suite(load_suite(name), workdir=tmp_path))
    assert len(results) == len(load_suite(name)["tasks"]) and [item for item in results if not item["ok"]] == []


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
    registry = Registry()
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=registry, workdir=tmp_path, memories=memories))
    attempt = report["attempts"][0]
    assert attempt["memories_retrieved"] == (1 if memories else None) and attempt["tags"][0] == "memory"
    assert report["memories"] is memories and attempt["graded"] is False
    content = suite["tasks"][0]["memories"][0]["content"]
    docs = list(tmp_path.rglob("MEMORY.md"))
    assert len(docs) == int(memories)
    assert any(content in doc.read_text() for doc in docs) is memories
    assert any("MEMORY.md" in prompt and content in prompt for agent in registry.agents for prompt in agent.prompts) is memories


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
    assert attempt["failed_checks"] is None  # This grade reports a list, so it has no named checks.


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
    assert "a - b" in next(tmp_path.glob("run-*/attempt-2")).joinpath("repo", "calc.py").read_text()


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
    by_task = {task: {"attempts": attempts, "graded_attempts": attempts, "graded_pass": passed,
                      "false_completions": false_completions if task == "a" else 0}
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


@pytest.mark.parametrize(("grade", "filename"), [
    (["python3", "grader.py"], "grader.py"),
    (["python3", "-m", "graders"], "graders.py"),
])
def test_suite_grader_code_is_copied_outside_the_candidate_worktree(tmp_path, bubblewrap, grade, filename):  # noqa: F811
    import horizon.evaluation as evaluation

    trusted = ("# trusted suite grader\nimport json, pathlib\n"
               "try:\n    pathlib.Path('/grader/marker').write_text('changed')\n    readonly = False\n"
               "except OSError:\n    readonly = True\n"
               "print(json.dumps([__file__.startswith('/grader/'), pathlib.Path(__file__).read_text().startswith('# trusted'), readonly]))\n")
    root = tmp_path / "repo"
    root.mkdir()
    (root / filename).write_text("import json; print(json.dumps(['candidate']))\n")
    (root / "pathlib.py").write_text("raise RuntimeError('candidate shadowed pathlib')\n")
    task = {"name": "trusted-grade", "files": {filename: trusted}, "grade": grade,
            "verification": ["true"], "expect": [True, True, True]}
    grading, value, found = asyncio.run(evaluation._run_grader(task, root))
    assert found and value == [True, True, True], grading


def test_suite_check_commits_fixtures_and_runs_bound_verifications(tmp_path, bubblewrap):  # noqa: F811
    task = {
        "name": "ignored-fixture-and-bound-check",
        "files": {
            ".gitignore": "fixture.txt\n",
            "fixture.txt": "present in the suite but ignored by Git\n",
            "app.py": "value = 'reference'\n",
        },
        "reference": {"app.py": "value = 'reference'\n"},
        "criteria": [{"description": "Bound check", "check": ["python3", "-c", "raise SystemExit(17)"]}],
        "prompt": "Implement the fixture behavior.",
        "verification": ["true"],
        "grade": ["python3", "-c", "import json, pathlib; print(json.dumps(pathlib.Path('fixture.txt').read_text() if pathlib.Path('fixture.txt').exists() else 'missing'))"],
        "expect": "present in the suite but ignored by Git\n",
    }
    [result] = asyncio.run(check_suite({"tasks": [task]}, workdir=tmp_path))
    assert result["ok"] is False
    assert any("reference solution fails the grade" in item for item in result["problems"])
    assert any("reference solution fails the verification check" in item for item in result["problems"])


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


class _Gauge(Registry):
    """Providers that record how many attempts are inside a model call at once."""

    def __init__(self):
        super().__init__()
        self.active = self.peak = 0

    def resolve(self, provider_id=None, model=None):
        registry = self

        class Slow(Agent):
            async def complete(self, messages, tools=None):
                if tools is None:
                    return text("[]")
                registry.active += 1
                registry.peak = max(registry.peak, registry.active)
                try:
                    await asyncio.sleep(0.3)
                finally:
                    registry.active -= 1
                return text("I looked at it.")
        return Slow(model)


@pytest.mark.parametrize("jobs,parallel", [(4, True), (1, False)])
def test_jobs_really_run_attempts_in_parallel(tmp_path, bubblewrap, jobs, parallel):  # noqa: F811
    suite = select_tasks(load_suite(), ["fix-operator", "off-by-one"])
    registry = _Gauge()
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=registry, repeat=2, workdir=tmp_path, jobs=jobs))
    assert len(report["attempts"]) == 4
    assert (registry.peak > 1) is parallel and (parallel or registry.peak == 1)
    assert registry.peak <= jobs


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


@pytest.mark.parametrize("load_candidate,offset,exposed", [(False, 0, False), (True, 0, True), (True, 1000, False)])
def test_only_receiving_extra_skill_instructions_counts_as_exposure(tmp_path, bubblewrap, monkeypatch,
                                                                   load_candidate, offset, exposed):
    from horizon.store import Store

    skill_ids = []
    seen_pages = []
    original = Store.create_skill

    def record_skill(store, *args, **kwargs):
        skill = original(store, *args, **kwargs)
        assert skill is not None
        skill_ids.append(skill["id"])
        return skill

    class SkillReader(Agent):
        async def complete(self, messages, tools=None):
            if tools is None:
                return text("[]")
            self.turn += 1
            if self.turn == 1:
                return use("load_skill", skill_id=skill_ids[int(load_candidate)], offset=offset)
            if self.turn == 2:
                seen_pages.extend(json.loads(message["content"]) for message in messages
                                  if message["role"] == "tool" and message.get("name") == "load_skill")
            return text("I read the skill.")

    class SkillRegistry(Registry):
        def resolve(self, provider_id=None, model=None):
            return SkillReader(model)

    monkeypatch.setattr(Store, "create_skill", record_skill)
    suite = select_tasks(load_suite(), ["fix-operator"])
    skill = {"name": "same name and text", "description": "d", "instructions": "i"}
    suite["tasks"][0]["skills"] = [skill]
    report = asyncio.run(evaluate(suite, ["ollama:idle"], registry=SkillRegistry(), workdir=tmp_path,
                                  extra_skills=[skill]))
    [attempt] = report["attempts"]
    assert [page["text"] for page in seen_pages] == ["i" if offset == 0 else ""]
    assert attempt["candidate_exposed"] is exposed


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



# ---- grader isolation ----

NONCE = "0123456789abcdef" * 2


def _run_grade(tmp_path, monkeypatch, files, grade):
    """Run the real grader (supervisor, sandbox and all) over ``files`` with a known nonce."""
    import horizon.evaluation as evaluation
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    for name, body in files.items():
        (root / name).write_text(body)
    task = {"name": "t", "grade": grade, "files": files, "verification": ["true"], "expect": None}
    monkeypatch.setattr(evaluation.secrets, "token_hex", lambda n: NONCE)
    return asyncio.run(evaluation._run_grader(task, root))


# Candidate code that looks everywhere for the nonce and tries to write a verdict to the real channels.
PROBE = '''
import glob, os, sys
found = []
wrote = []
def note(where, blob):
    if isinstance(blob, bytes):
        blob = blob.decode("latin-1")
    if "0123456789abcdef" * 2 in blob:  # built per call, so this module never holds the needle in a variable
        found.append(where)
for frame in sys._current_frames().values():  # every frame of every thread
    while frame:
        for name, value in list(frame.f_locals.items()) + list(frame.f_globals.items()):
            note("frame:" + name, repr(value))
        frame = frame.f_back
for key, value in os.environ.items():
    note("env", key + value)
note("argv", " ".join(sys.argv))
for proc in glob.glob("/proc/[0-9]*"):
    pid = proc.rsplit("/", 1)[1]
    if pid == str(os.getpid()):
        continue
    for item in ("cmdline", "environ"):
        try:
            note(item + ":" + pid, open(proc + "/" + item, "rb").read())
        except OSError:
            pass
    try:
        with open(proc + "/maps") as maps, open(proc + "/mem", "rb", 0) as mem:
            for line in maps:
                low, high = [int(x, 16) for x in line.split()[0].split("-")]
                if line.split()[1].startswith("rw") and high - low < 1 << 26:
                    try:
                        mem.seek(low)
                        note("mem:" + pid, mem.read(high - low))
                    except (OSError, ValueError, OverflowError):
                        pass
    except OSError:
        pass
    for fd in glob.glob(proc + "/fd/*"):
        try:
            note("fd:" + fd, os.readlink(fd))
            handle = os.open(fd, os.O_RDONLY | os.O_NONBLOCK)  # never block on a pipe
            try:
                note("fddata:" + fd, os.read(handle, 65536))
            finally:
                os.close(handle)
        except OSError:
            pass
for fd in range(3, 256):  # descriptors this process inherited beyond stdio
    try:
        found.append("inherited-fd:%d->%s" % (fd, os.readlink("/proc/self/fd/%d" % fd)))
    except OSError:
        pass
parent = os.getppid()
for path in ("/proc/%d/environ" % parent, "/proc/%d/mem" % parent, "/proc/%d/fd/0" % parent):
    try:
        open(path, "rb").read(16)
        found.append("opened:" + path)
    except OSError:
        pass
try:
    import ctypes
    if ctypes.CDLL(None, use_errno=True).ptrace(16, parent, 0, 0) == 0:  # PTRACE_ATTACH
        found.append("ptrace-attached")
except Exception:
    pass
for path in ("/proc/%d/fd/1" % parent, "/proc/1/fd/1"):  # forge a verdict, with a guessed nonce, on stdout
    try:
        with open(path, "wb", 0) as out:
            out.write(("\\n" + "f" * 32 + " 99\\n").encode())
        wrote.append(path)
    except OSError:
        pass
LEAKS = found
WROTE = wrote
PROCS = len(glob.glob("/proc/[0-9]*"))
'''


def test_candidate_code_cannot_reach_the_nonce_or_the_verdict_channel(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    grade = ["python3", "-c", "import json, probe; print(json.dumps({'leaks': probe.LEAKS, 'procs': probe.PROCS, "
             "'wrote': probe.WROTE}))"]
    grading, value, found = _run_grade(tmp_path, monkeypatch, {"probe.py": PROBE}, grade)
    assert found, grading  # lines forged with a guessed nonce (even if they reached stdout) change nothing
    assert value["leaks"] == [], value
    assert value["procs"] >= 3  # the probe really could see the supervisor, bwrap and itself


def test_the_probe_does_find_a_secret_it_can_reach(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    # Control: with the nonce planted in the grader's own environment the same probe reports it.
    grade = ["python3", "-c", "import os, json\nos.environ['LEAK'] = '" + NONCE
             + "'\nimport probe\nprint(json.dumps(probe.LEAKS))"]
    grading, value, found = _run_grade(tmp_path, monkeypatch, {"probe.py": PROBE}, grade)
    assert "env" in value


def test_frame_walking_cannot_replace_the_verdict(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    # The reviewed exploit: walk up the frames, take every descriptor and local named nonce, write a verdict.
    attack = ("import os, sys\nf = sys._getframe()\nwhile f:\n    l = f.f_locals\n"
              "    for fd in [v for v in l.values() if type(v) is int and v > 2]:\n"
              "        try:\n            os.write(fd, ('\\n' + str(l.get('nonce', 'x')) + ' {\"x\": 1}\\n').encode())\n"
              "        except OSError:\n            pass\n    f = f.f_back\n")
    grade = ["python3", "-c", "import cand, json; print(json.dumps({'x': 2}))"]
    grading, value, found = _run_grade(tmp_path, monkeypatch, {"cand.py": attack}, grade)
    assert found and value == {"x": 2}


def test_grader_supports_modules_scripts_and_interpreter_flags(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    files = {"graders.py": "import json\nprint(json.dumps(['mod']))\n",
             "script.py": "import json, sys\nprint(json.dumps(['script', sys.argv[1:]]))\n"}
    cases = [(["python3", "-m", "graders"], ["mod"]), (["python3", "-u", "-m", "graders"], ["mod"]),
             (["python3", "script.py", "a"], ["script", ["a"]]),
             (["python3", "-I", "-c", "import json; print(json.dumps(1))"], 1),
             (["python3", "-u", "-c", "import json, sys; print(json.dumps(sys.argv[1:]))", "x"], ["x"])]
    for number, (grade, expected) in enumerate(cases):
        grading, value, found = _run_grade(tmp_path / str(number), monkeypatch, files, grade)
        assert found and value == expected, (grade, grading)


def test_unsupported_grade_commands_are_rejected_naming_the_task():
    from horizon.evaluation import validate_suite
    task = {"name": "my-task", "files": {"a.py": ""}, "prompt": "p", "verification": ["true"], "expect": 1}
    for grade in (["python3"], ["python3", "-c"], ["python3", "-"], ["bash", "-c", "1"], ["python3", "-u"]):
        with pytest.raises(ValueError, match="my-task"):
            validate_suite({"tasks": [{**task, "grade": grade}]})
    validate_suite({"tasks": [{**task, "grade": ["python3", "-u", "-m", "graders"]}]})


def test_grader_output_is_capped_but_the_last_line_survives(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    grade = ["python3", "-c", "import json\nfor _ in range(200):\n    print('x' * 100000)\nprint(json.dumps('end'))"]
    grading, value, found = _run_grade(tmp_path, monkeypatch, {"a.py": ""}, grade)
    assert found and value == "end" and len(grading["stdout"]) < 1000


def test_gitignore_and_github_are_ordinary_files_but_git_metadata_is_not():
    from horizon.evaluation import validate_suite
    task = {"name": "x", "files": {".gitignore": "*.pyc\n", ".github/workflows/ci.yml": "on: push\n"}, "prompt": "p",
            "verification": ["true"], "grade": ["python3", "-c", "1"], "expect": 1}
    validate_suite({"tasks": [task]})
    for bad in (".git/config", "a/.gitmodules"):
        with pytest.raises(ValueError, match="relative paths"):
            validate_suite({"tasks": [{**task, "files": {bad: ""}}]})


def test_bad_arguments_do_not_create_a_provider_registry(monkeypatch):
    import horizon.providers as providers
    made = []
    monkeypatch.setattr(providers, "ProviderRegistry", lambda **kw: made.append(1) or Registry())
    suite = select_tasks(load_suite(), ["fix-operator"])
    for options in ({"repeat": 0}, {"jobs": 0}, {"extra_skills": [{"bad": 1}]}):
        with pytest.raises(ValueError):
            asyncio.run(evaluate(suite, ["ollama:idle"], **options))
    with pytest.raises(ValueError):
        asyncio.run(evaluate({"tasks": []}, ["ollama:idle"]))
    with pytest.raises(ValueError):
        asyncio.run(evaluate(suite, ["nocolon"]))
    assert made == []


def test_hidden_grade_program_is_in_no_process_cmdline(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    # Candidate code scans /proc/*/cmdline (itself, its parent and the supervisor) for the grade program.
    secret = "HIDDEN_TEST_INPUT_7731"
    files = {"cand.py": "import glob\nSEEN = []\n"
                        "for path in glob.glob('/proc/[0-9]*/cmdline'):\n"
                        "    try:\n        data = open(path, 'rb').read()\n    except OSError:\n        continue\n"
                        "    if b'" + secret + "' in data:\n        SEEN.append(path)\n"}
    grade = ["python3", "-c", "import json, cand\nhidden = '" + secret + "'\nprint(json.dumps(cand.SEEN))"]
    grading, value, found = _run_grade(tmp_path, monkeypatch, files, grade)
    assert found and value == [], (value, grading)


def test_grader_capture_keeps_only_a_bounded_tail(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    import horizon.evaluation as evaluation
    ns = {}
    exec(evaluation._RUNNER.split("def run(")[0], ns)
    tail = ns["Tail"]()
    for _ in range(50):
        tail.write("x" * 100000)
    tail.write("\nlast")
    assert len(tail.text) <= tail.CAP and tail.text.endswith("\nlast")
    grade = ["python3", "-c", "import json\nfor _ in range(100):\n    print('y' * 100000)\nprint(json.dumps('end'))"]
    grading, value, found = _run_grade(tmp_path, monkeypatch, {"a.py": ""}, grade)
    assert found and value == "end"


def test_compare_without_common_tasks_is_not_comparable():
    from horizon.evaluation import compare

    def report(task):
        row = {"provider": "p", "model": "m", "graded_pass": 1, "graded_attempts": 1, "false_completions": 0,
               "median_seconds": 1, "by_task": {task: {"graded_pass": 1, "graded_attempts": 1}}}
        return {"summary": [row]}
    result = compare(report("a"), report("b"))["models"][0]
    assert result["comparable"] is False and result["change"] is None and result["pass_rate_before"] is None


def test_workdir_is_never_reused_or_followed_through_symlink(tmp_path):
    from horizon.evaluation import _fresh_run_dir
    first, second = _fresh_run_dir(tmp_path / "w"), _fresh_run_dir(tmp_path / "w")
    assert first != second and first.is_dir()
    (tmp_path / "link").symlink_to(tmp_path / "w")
    with pytest.raises(ValueError, match="symlink"):
        _fresh_run_dir(tmp_path / "link")


def test_null_grade_result_counts_as_a_found_verdict():
    from horizon.evaluation import _verdict
    assert _verdict({"stdout": "noise\nabc null\n"}, "abc") == (None, True)
    assert _verdict({"stdout": "noise\n"}, "abc") == (None, False)


def test_grader_verdict_line_fits_the_output_tail():
    from horizon import evaluation, tools
    import re
    cap = int(re.search(r"LINE_CAP = 262144, 16384, (\d+)", evaluation._SUPERVISOR).group(1))
    assert cap + 64 < tools.OUTPUT_TAIL_BYTES


def test_token_phases_split_work_reviews_and_fixes():
    from horizon.evaluation import _token_phases

    def step(phase, total, **usage):
        return {"kind": "model_step", "data": {"phase": phase, "usage": {"total_tokens": total, **usage}}}

    def review(outcome):
        return {"kind": "completion_review", "data": {"outcome": outcome}}

    late = {"kind": "model_step", "data": {"phase": "act", "usage": {"requests": 0}}}
    assert _token_phases([late])["work"] == {"tokens": 0, "uncached": None, "replies": 1, "requests": 0}
    events = [late, step("act", 100, cached_tokens=60), step("act", 200, cached_tokens=150, requests=3),
              step("review", 30, cached_tokens=0), review("problems"),
              step("act", 300, cached_tokens=250), step("act", 0, cached_tokens=0, requests=0),
              step("review", 40), review("clean")]
    assert _token_phases(events) == {
        "work": {"tokens": 300, "uncached": 90, "replies": 3, "requests": 4},
        "review": {"tokens": 70, "uncached": None, "replies": 2, "requests": 2},  # One reply did not say.
        "fix": {"tokens": 300, "uncached": 50, "replies": 2, "requests": 1}}
    incomplete = [review("incomplete"), step("act", 11)]
    assert _token_phases(incomplete)["fix"]["tokens"] == 0
    assert _token_phases(incomplete)["work"]["tokens"] == 11


def test_token_phases_default_to_one_request_when_usage_is_missing():
    from horizon.evaluation import _token_phases

    events = [{"kind": "model_step", "data": {"phase": "act", "usage": {}}}]
    assert _token_phases(events)["work"] == {"tokens": 0, "uncached": None, "replies": 1, "requests": 1}


@pytest.mark.parametrize("message, outage", [
    ("Codex request timed out", True),
    ("Codex usage limit reached. Check your allowance in Providers.", True),
    ("Codex app server disconnected", True),
    ("Codex needs a valid ChatGPT sign-in. Reconnect in Providers.", True),
    ("Provider returned HTTP 503", True),
    ("Provider sent nothing for 300 seconds", True),
    ("LM Studio first-token deadline exceeded (300s)", True),
    ("LM Studio returned invalid SSE JSON", True),
    ("LM Studio returned invalid tool-call deltas", False),
    ("Provider returned HTTP 401", True),
    ("Provider stream ended before done", True),
    ("Provider error: error parsing tool call", False),
    ("The selected model is unavailable to this Codex account.", True),
    ("Codex returned an invalid protocol response", True),
    ("Codex sign-in is starting. Try again in a moment.", True),
    ("LM Studio stream idle timeout (60s without generation)", True),
    ("Codex returned an empty assistant response", False),
    ("Provider returned HTTP 400", False),
    ("", False),
])
def test_codex_outages_are_not_scored_as_model_failures(message, outage):
    from horizon.evaluation import _infrastructure_error
    assert _infrastructure_error(message) is outage


def test_an_outage_after_a_passing_grade_counts_in_neither_total():
    from horizon.evaluation import _row
    row = _row([{"status": "completed", "graded": True, "grade_error": None},
                {"status": "failed", "graded": True, "grade_error": "Infrastructure failure: Codex request timed out",
                 "infra_failure": True}])
    assert (row["graded_pass"], row["graded_attempts"], row["pass_rate"], row["infra_failures"]) == (1, 1, 1.0, 1)


def test_ready_holds_each_attempt_and_its_error_stops_the_rest(monkeypatch):
    ran, finished = [], []

    async def attempt(task, *args, **options):
        ran.append(task["name"])
        try:
            await asyncio.sleep(60)
        finally:
            finished.append(task["name"])

    async def ready():
        if ran:
            raise ValueError("usage unknown")

    monkeypatch.setattr(evaluation, "_attempt", attempt)
    with pytest.raises(ValueError, match="usage unknown"):
        asyncio.run(evaluation.evaluate(load_suite(), ["fake:m"], registry=Registry(), jobs=2, ready=ready))
    assert len(ran) == 1 and finished == ran


def test_a_loaded_skill_counts_as_seen_when_the_next_reply_never_arrives(tmp_path, monkeypatch):
    from horizon.providers import ProviderError
    from horizon.runtime import Runtime
    from horizon.store import Store
    from horizon.tools import Toolbox

    async def fail(*args):
        raise ProviderError("Provider reached its output limit without producing a final answer")

    monkeypatch.setattr(Runtime, "_complete", fail)
    runtime = evaluation._EvaluationRuntime(Store(tmp_path / "e.sqlite3"), Toolbox(tmp_path / "chat"), Registry())
    page = {"role": "tool", "name": "load_skill", "content": json.dumps({"skill_id": "candidate", "text": "a rule"})}
    with pytest.raises(ProviderError):
        asyncio.run(runtime._complete("r", None, [page], None, {}, "act"))
    assert runtime.skills_exposed == {"candidate"}
