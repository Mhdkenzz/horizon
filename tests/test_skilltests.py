"""Automatic skill tests: which drafts are tested, when, how a test saves work, and the server's worker."""
import asyncio
import json
import os
import signal
import sys
import time
from fractions import Fraction

import pytest

from horizon import skillgate, skilltests
from horizon.cli import main
from horizon.codex import Codex
from horizon.providers import ProviderError
from horizon.skillgate import luck
from horizon.store import Store, skill_hash, skill_test_passed
from test_ade import bubblewrap, text, use  # noqa: F401  (fixture)
from test_evaluation import Registry as EvalRegistry
from test_skillgate import SUITE, api_client, report, suite_for


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "s.sqlite3")


def age(store, **ago):
    """Make every skill and run look this old."""
    with store._connection() as conn:
        for table in ("skills", "runs"):
            conn.execute(f"UPDATE {table} SET updated_at = ?", (skilltests._cutoff(**ago),))


def draft(store, title="Fix parsers"):
    return store.create_skill(title, "d", "1. do it")["id"]


def fake_evaluate(monkeypatch, before, after, used=None):
    """Replace real eval runs. Records each call as (skill title or None, task names)."""
    calls = []

    async def fake(suite, targets, **options):
        names = [task["name"] for task in suite["tasks"]]
        extra = options.get("extra_skills")
        calls.append((extra[0]["name"] if extra else None, names))
        rates = after if extra else before
        data = report({name: rates[name] for name in names}, repeat=options["repeat"], extra=["x"] if extra else ())
        if extra and used is not None:
            for name in names:
                data["summary"][0]["by_task"][name]["candidate_exposed"] = used
        return data

    monkeypatch.setattr(skillgate, "evaluate", fake)
    return calls


def gate(store, ident, names, **options):
    return asyncio.run(skillgate.gate_skill(store, ident, suite_for(names), "p:m", repeat=3, tags=None, **options))


# ---- the rule ----

def rows(passes, attempts=3):
    return {name: {"graded_pass": count, "graded_attempts": attempts} for name, count in passes.items()}


def test_luck_is_an_exact_stratified_test():
    assert luck(rows({"a": 0}), rows({"a": 3})) == Fraction(1, 20)
    assert luck(rows({"a": 0, "b": 0}), rows({"a": 3, "b": 3})) == Fraction(1, 400)
    assert luck(rows({"a": 0, "b": 3}), rows({"a": 3, "b": 3})) == Fraction(1, 20)  # a solved task adds nothing
    assert luck(rows({"a": 2}), rows({"a": 2})) > Fraction(1, 2)
    assert luck(rows({"a": 3}), rows({"a": 0})) == 1


def test_a_useless_skill_rarely_passes_on_flaky_tasks():
    import random
    rng = random.Random(7)
    passed = 0
    for _ in range(400):
        draw = lambda: rows({name: sum(rng.random() < 0.5 for _ in range(3)) for name in "abcdefgh"})  # noqa: E731
        passed += luck(draw(), draw()) <= Fraction("0.05")
    assert passed <= 400 * 0.08


# ---- saving work ----

def test_tasks_with_room_run_first_and_a_hopeless_skill_stops_early(monkeypatch, store):
    calls = fake_evaluate(monkeypatch, {"solid": 1, "easy": 1, "hard": 0, "harder": 0},
                          {"solid": 1, "easy": 1, "hard": 0, "harder": 0})
    result = gate(store, draft(store), ["solid", "easy", "hard", "harder"])
    with_skill = [names for skill, names in calls if skill]
    assert result["decision"] == "rejected" and "no clear gain" in result["reason"]
    assert with_skill == [["hard"], ["harder"]]  # the tasks it already passes were never run again


def test_a_skill_that_breaks_a_task_stops_there(monkeypatch, store):
    calls = fake_evaluate(monkeypatch, {"hard": 0, "solid": 1, "easy": 1}, {"hard": 1, "solid": 0, "easy": 1})
    result = gate(store, draft(store), ["hard", "solid", "easy"])
    assert result["decision"] == "rejected" and "regressed: solid" in result["reason"]
    assert [names for skill, names in calls if skill] == [["hard"], ["solid"]]


def test_one_lost_pass_is_reported_but_does_not_block(monkeypatch, store):
    fake_evaluate(monkeypatch, {"a": 0, "b": 0, "c": 1}, {"a": 1, "b": 1, "c": 2 / 3})
    result = gate(store, draft(store), "abc")
    assert result["decision"] == "passed" and result["gate"]["slipped"] == ["c"] and not result["gate"]["regressed"]


def test_no_room_to_improve_is_inconclusive_without_running_the_skill(monkeypatch, store):
    calls = fake_evaluate(monkeypatch, {"a": 1, "b": 1}, {})
    ident = draft(store)
    result = gate(store, ident, "ab")
    assert (result["decision"], result["gate"]["cause"]) == ("inconclusive", "no_room")
    assert "6 of 6" in result["reason"] and store.get_skill(ident)["status"] == "draft"
    assert not any(skill for skill, _ in calls)


def test_an_unused_skill_stops_once_the_tasks_with_room_are_done(monkeypatch, store):
    calls = fake_evaluate(monkeypatch, {"hard": 0, "solid": 1}, {"hard": 1, "solid": 1}, used=0)
    result = gate(store, draft(store), ["hard", "solid"])
    assert (result["decision"], result["gate"]["cause"]) == ("inconclusive", "unused")
    assert [names for skill, names in calls if skill] == [["hard"]]


def test_finished_tasks_are_reused_by_the_next_skill_and_after_a_restart(monkeypatch, store, tmp_path):
    before, after = {"a": 0, "b": 1}, {"a": 1, "b": 1}
    calls = fake_evaluate(monkeypatch, before, after)
    first, second = draft(store, "One"), draft(store, "Two")
    assert gate(store, first, "ab", cache_dir=tmp_path / "cache")["decision"] == "passed"
    assert [skill for skill, _ in calls] == [None, None, "One", "One"]
    calls.clear()
    assert gate(store, second, "ab", cache_dir=tmp_path / "cache")["decision"] == "passed"
    assert [skill for skill, _ in calls] == ["Two", "Two"]
    calls.clear()  # tested again with nothing changed: every task is already on disk
    assert gate(store, second, "ab", cache_dir=tmp_path / "cache")["decision"] == "passed" and not calls


def test_an_outage_is_retried_and_never_cached(monkeypatch, store, tmp_path):
    monkeypatch.setattr(skillgate, "INFRA_RETRY_SECONDS", 0)
    fake_evaluate(monkeypatch, {"a": 0}, {"a": 1})
    working, failures = skillgate.evaluate, [1, 1]

    async def flaky(suite, targets, **options):
        data = await working(suite, targets, **options)
        if failures:
            data["summary"][0]["by_task"]["a"]["infra_failures"] = failures.pop()
        return data

    monkeypatch.setattr(skillgate, "evaluate", flaky)
    assert gate(store, draft(store), "a", cache_dir=tmp_path / "cache")["decision"] == "passed"
    failures[:] = [1] * 3
    result = gate(store, draft(store, "Other"), "a")
    assert (result["decision"], result["gate"]["cause"]) == ("inconclusive", "infra")
    # The same outcome again counts up, so the automatic retry can give up.
    failures[:] = [1] * 3
    assert gate(store, result["skill"]["id"], "a")["gate"]["tries"] == 2


# ---- which drafts are tested ----

def test_pending_skips_fresh_and_tested_drafts(store):
    ident = draft(store)
    assert skilltests.pending(store, "k") == []  # may still be rewritten or edited
    age(store, hours=1)
    assert [skill["id"] for skill in skilltests.pending(store, "k")] == [ident]

    def record(**fields):
        store.set_skill_gate(ident, "draft", {"skill_hash": skill_hash(store.get_skill(ident)), "test_key": "k", **fields})

    record(decision="passed")
    assert not skilltests.pending(store, "k", settled=False) and not skilltests.pending(store, "new", settled=False)
    record(decision="inconclusive", cause="no_room")
    assert not skilltests.pending(store, "k", settled=False)
    assert skilltests.pending(store, "harder tasks", settled=False)
    record(decision="inconclusive", cause="infra", tries=2)
    age(store, hours=11)
    assert not skilltests.pending(store, "k")
    age(store, hours=13)
    assert skilltests.pending(store, "k")
    record(decision="inconclusive", cause="infra", tries=skilltests.MAX_OUTAGE_TRIES)
    age(store, days=60)
    assert not skilltests.pending(store, "k")
    store.update_skill(ident, instructions="1. something else")  # an edit drops the old result
    assert store.get_skill(ident)["gate"] is None and skilltests.pending(store, "k", settled=False)


def test_user_activity_holds_tests(store):
    assert not skilltests.user_active(store)
    run = store.create_run(store.create_conversation("t")["id"], "m")["id"]
    assert skilltests.user_active(store)
    store.update_run(run, "completed")
    assert skilltests.user_active(store)
    age(store, minutes=skilltests.IDLE_MINUTES + 1)
    assert not skilltests.user_active(store)


def test_target_and_suite_come_from_the_environment_or_the_default_model(store, monkeypatch, tmp_path):
    monkeypatch.delenv("HORIZON_SKILL_TEST_TARGET", raising=False)
    monkeypatch.delenv("HORIZON_SKILL_TEST_SUITE", raising=False)
    monkeypatch.setenv("HORIZON_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_MODEL", "small")
    assert skilltests.default_target(store) == "ollama:small"  # nothing picked in the app yet
    with store._connection() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS app_preferences(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO app_preferences(key, value) VALUES ('model', ?)",
                     (json.dumps({"provider": "ollama", "model": "qwen3:4b"}),))
    tasks, target, key = skilltests.configuration(store)
    assert target == "ollama:qwen3:4b" and tasks["tasks"][:len(SUITE["tasks"])] == SUITE["tasks"]
    path = tmp_path / "hard.json"
    path.write_text(json.dumps(suite_for("ab")))
    monkeypatch.setenv("HORIZON_SKILL_TEST_SUITE", str(path))
    monkeypatch.setenv("HORIZON_SKILL_TEST_TARGET", "codex:m")
    tasks, target, other = skilltests.configuration(store)
    assert len(tasks["tasks"]) == 2 and target == "codex:m" and other != key
    monkeypatch.setenv("HORIZON_SKILL_TEST_SUITE", f"core, {path}")
    tasks = skilltests.configuration(store)[0]
    assert tasks["name"] == "core+t" and len(tasks["tasks"]) == len(SUITE["tasks"]) + 2


def test_default_suites_include_the_hard_one_once_it_is_installed(monkeypatch, tmp_path):
    from horizon import evaluation
    monkeypatch.setitem(evaluation.BUILTIN_SUITES, "hard", tmp_path / "hard.json")
    (tmp_path / "hard.json").write_text(json.dumps({**suite_for("ab"), "name": "hard"}))
    assert skilltests.load_suites()["name"] == "core+hard"
    monkeypatch.delitem(evaluation.BUILTIN_SUITES, "hard")
    assert skilltests.load_suites()["name"] == "core"


# ---- the command and the worker ----

def test_cli_tests_every_untested_draft(monkeypatch, store, tmp_path, capsys):
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(suite_for("ab")))
    fake_evaluate(monkeypatch, {"a": 0, "b": 1}, {"a": 1, "b": 1})
    ident = draft(store)
    command = ["skills", "test", "--db", store.path, "--target", "p:m", "--suite", str(path)]
    assert main(command) == 0
    out = capsys.readouterr().out
    assert "passed" in out and f"horizon skill activate {ident}" in out and skill_test_passed(store.get_skill(ident))
    assert main(command) == 0 and "No untested skills" in capsys.readouterr().out
    with skilltests._one_at_a_time(skilltests.cache_directory(store)):
        assert main(command) == 2 and "already running" in capsys.readouterr().err


def test_worker_waits_for_idle_and_backs_off_after_a_crash(monkeypatch, store):
    monkeypatch.setenv("HORIZON_SKILL_TEST_TARGET", "p:m")
    ident = draft(store)
    run = store.create_run(store.create_conversation("t")["id"], "m")["id"]
    tester, tested = skilltests.SkillTester(store, store.path), []

    async def crash(skill):
        assert tester.testing == skill
        tested.append(skill)
        return 1, "boom"

    monkeypatch.setattr(tester, "_test", crash)
    age(store, hours=1)
    store.update_run(run, "running")
    asyncio.run(tester.scan_once())
    assert tested == []
    age(store, hours=1)
    store.update_run(run, "completed")
    age(store, hours=1)
    asyncio.run(tester.scan_once())
    asyncio.run(tester.scan_once())
    assert tested == [ident] and tester.testing is None


def test_worker_is_off_when_disabled_or_without_a_sandbox(monkeypatch, store):
    tester = skilltests.SkillTester(store, store.path)
    monkeypatch.setattr(skilltests, "trusted_executable", lambda name: "/usr/bin/bwrap")
    assert not tester.enabled()  # conftest switches it off
    monkeypatch.setenv("HORIZON_SKILL_TESTS", "1")
    assert tester.enabled() and not skilltests.SkillTester(store, ":memory:").enabled()
    monkeypatch.setattr(skilltests, "trusted_executable", lambda name: None)
    assert not tester.enabled()


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_stopping_the_server_stops_the_test_process(store, monkeypatch):
    tester, started = skilltests.SkillTester(store, store.path), []
    real = asyncio.create_subprocess_exec

    async def sleeper(*args, **options):
        assert args[1:5] == ("-m", "horizon", "skills", "test") and "--when-idle" in args
        started.append(await real(sys.executable, "-c", "import time; time.sleep(60)", **options))
        return started[0]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", sleeper)

    async def scenario():
        task = asyncio.create_task(tester._test("s"))
        while not started:
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return started[0].returncode

    began = time.monotonic()
    assert asyncio.run(scenario()) == -signal.SIGTERM and time.monotonic() - began < 5


# ---- approval over HTTP ----

def test_owner_approves_or_rejects_a_passed_skill(tmp_path):
    client, store, _ = api_client(tmp_path)
    good, bad = draft(store, "Good"), draft(store, "Bad")
    assert client.get("/api/skills/tests").json() == {"waiting": 0, "testing": None}
    for ident in (good, bad):
        store.set_skill_gate(ident, "draft", {"decision": "passed", "skill_hash": skill_hash(store.get_skill(ident))})
    assert client.get("/api/skills/tests").json()["waiting"] == 2
    # Approving needs no force; approving edited text in the same request does.
    changed = client.patch(f"/api/skills/{good}", json={"status": "active", "instructions": "1. other"})
    assert changed.status_code == 409 and store.get_skill(good)["status"] == "draft"
    approved = client.patch(f"/api/skills/{good}", json={"status": "active"}).json()["skill"]
    assert approved["status"] == "active" and json.loads(approved["gate"])["decision"] == "activated"
    assert client.patch(f"/api/skills/{bad}", json={"status": "rejected"}).json()["skill"]["status"] == "rejected"
    assert client.get("/api/skills/tests").json()["waiting"] == 0
    # An approved skill can be paused and resumed without another test.
    assert client.patch(f"/api/skills/{good}", json={"status": "paused"}).status_code == 200
    assert client.patch(f"/api/skills/{good}", json={"status": "active"}).status_code == 200


# ---- end to end with real eval runs and a scripted model ----

def test_a_helpful_skill_passes_a_real_test(tmp_path, bubblewrap, store):  # noqa: F811
    """The scripted model only fixes the bug after it has loaded the skill."""

    class Model:
        provider_id = "fake"
        model = "m"

        async def complete(self, messages, tools=None):
            index = next((message["content"] for message in messages
                          if "Active skill index" in str(message.get("content", ""))), "")
            results = [message for message in messages if message["role"] == "tool"]
            if "Check operators" not in index:
                return text("I could not find the bug.")
            if not results:
                page = json.loads(index[index.index("{"):index.rindex("}") + 1])
                return use("load_skill", skill_id=next(item["id"] for item in page["skills"]
                                                       if item["title"] == "Check operators"))
            if len(results) == 1:
                return use("replace_text", path="calc.py", before="a - b", after="a + b")
            if len(results) == 2:
                return use("run_verification", criteria=[])
            return text("Fixed.")

    class Registry(EvalRegistry):
        def resolve(self, provider_id=None, model=None):
            return Model()

    suite = {"name": "one", "tasks": [task for task in SUITE["tasks"] if task["name"] == "fix-operator"]}
    ident = store.create_skill("Check operators", "Find wrong operators", "1. Compare each operator with the name")["id"]
    result = asyncio.run(skillgate.gate_skill(store, ident, suite, "fake:m", tags=None, repeat=3, jobs=3,
                                              registry=Registry(), cache_dir=tmp_path / "cache"))
    assert result["decision"] == "passed", result["reason"]
    assert result["gate"]["with_skill_summary"]["candidate_exposed"] == 3 and result["gate"]["luck"] == 0.05
    assert store.get_skill(ident)["status"] == "draft"


# ---- Codex usage limit ----

def usage_reader(*readings):
    """Returns each reading in turn: percentages, or None for a failed read."""
    left = list(readings)

    async def read():
        used = left.pop(0)
        if used is None:
            raise ProviderError("Codex request timed out")
        return [{"used_percent": percent} for percent in used]

    read.left = left
    return read


@pytest.fixture
def no_waiting(monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(skilltests.asyncio, "sleep", sleep)
    return slept


def test_tests_wait_while_any_usage_window_is_at_the_limit(no_waiting):
    said, read = [], usage_reader([80, 10], [10, 75], [74.9, 10])
    asyncio.run(skilltests.wait_for_usage(read, 75, said.append))
    assert not read.left and no_waiting == [skilltests.USAGE_CHECK_SECONDS] * 2
    assert said == ["Codex usage is at 80%; waiting until it is below 75%."]


def test_unknown_usage_is_never_treated_as_unused(no_waiting):
    asyncio.run(skilltests.wait_for_usage(usage_reader(None, None, [1]), 75))
    with pytest.raises(ValueError, match="Could not read Codex usage"):
        asyncio.run(skilltests.wait_for_usage(usage_reader(None, None, None), 75))


def test_a_window_that_stays_full_ends_the_test(no_waiting):
    async def full():
        return [{"used_percent": 100}]

    with pytest.raises(ValueError, match="for 6 hours"):
        asyncio.run(skilltests.wait_for_usage(full, 75, lambda _: None))
    assert sum(no_waiting) == 6 * 3600


@pytest.mark.parametrize("target, limit, checks", [("codex:m", "", True), ("codex:m", "100", False), ("ollama:m", "", False)])
def test_only_codex_tests_check_usage_and_do_so_before_every_attempt(monkeypatch, store, tmp_path, target, limit, checks):
    monkeypatch.setenv("HORIZON_SKILL_TEST_MAX_USAGE", limit)
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(suite_for("ab")))
    order = []

    async def usage(self):
        order.append("usage")
        return [{"used_percent": 5}]

    async def fake(suite, targets, **options):
        for _ in range(options["repeat"] * len(suite["tasks"])):
            await options["ready"]()
            order.append("run")
        extra = options.get("extra_skills")
        data = report({task["name"]: 1 if extra else 0 for task in suite["tasks"]}, repeat=options["repeat"],
                      extra=["x"] if extra else ())
        data["summary"][0]["provider"], data["summary"][0]["model"] = target.split(":")
        return data

    monkeypatch.setattr(Codex, "usage", usage)
    monkeypatch.setattr(skillgate, "evaluate", fake)
    ident = draft(store)
    assert asyncio.run(skilltests.run_tests(store, [ident], target=target, suite=str(path), report=lambda _: None)) == 0
    assert order == (["usage", "run"] if checks else ["run"]) * 12


@pytest.mark.parametrize("value", ["0", "-1", "101", "nan", "most"])
def test_a_bad_usage_limit_is_refused(monkeypatch, value):
    monkeypatch.setenv("HORIZON_SKILL_TEST_MAX_USAGE", value)
    with pytest.raises(ValueError, match="HORIZON_SKILL_TEST_MAX_USAGE"):
        skilltests.max_usage()


def test_only_python_changes_discard_saved_results(tmp_path):
    (tmp_path / "a.py").write_text("x = 1")
    first = skillgate._harness(tmp_path)
    (tmp_path / "notes.md").write_text("new")
    assert skillgate._harness(tmp_path) == first
    (tmp_path / "a.py").write_text("x = 2")
    assert skillgate._harness(tmp_path) != first


def test_editing_a_models_instructions_discards_saved_results():
    from horizon.profiles import ModelProfile
    first, second = (ModelProfile("p", instructions=text_) for text_ in ("a", "b"))
    assert first.identity() != second.identity()
    assert first.describe() == second.describe()  # shown in the app and in reports, so it gives nothing away


def test_picking_another_default_model_ends_the_wait_for_codex(monkeypatch, store, tmp_path, no_waiting):
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(suite_for("ab")))
    picks, said = ["codex:m", "codex:m", "codex:m", None, "ollama:local"], []
    monkeypatch.setattr(skilltests, "default_target", lambda _: picks.pop(0))

    async def usage(self):
        return [{"used_percent": 80}]

    async def fake(suite, targets, **options):
        await options["ready"]()
        raise AssertionError("must not run")

    monkeypatch.setattr(Codex, "usage", usage)
    monkeypatch.setattr(skillgate, "evaluate", fake)
    ident = draft(store)
    assert asyncio.run(skilltests.run_tests(store, [ident], suite=str(path), when_idle=True, report=said.append)) == 0
    assert not picks and "default model changed" in said[-1] and store.get_skill(ident)["gate"] is None


def test_a_pass_says_where_the_skill_was_used(monkeypatch, store):
    fake_evaluate(monkeypatch, {"a": 0, "b": 1}, {"a": 1, "b": 1})
    working = skillgate.evaluate

    async def partly_used(suite, targets, **options):
        data = await working(suite, targets, **options)
        if options.get("extra_skills") and "b" in data["summary"][0]["by_task"]:
            data["summary"][0]["by_task"]["b"]["candidate_exposed"] = 0
        return data

    monkeypatch.setattr(skillgate, "evaluate", partly_used)
    result = gate(store, draft(store), "ab")
    assert result["decision"] == "passed" and result["reason"].endswith("the model used it only on a")
    monkeypatch.setattr(skillgate, "evaluate", working)
    assert "used it only" not in gate(store, draft(store, "Other"), "ab")["reason"]
