import asyncio
import json

import pytest

from horizon import skillgate
from horizon.cli import main, parser
from horizon.evaluation import _tasks_hash, load_suite
from horizon.learning import MODEL_PROVENANCE, improve_draft, propose_skill
from horizon.store import Store, skill_gate_valid, skill_hash, skill_test_passed

SUITE = load_suite()


def make_store(tmp_path=None):
    store = Store(":memory:" if tmp_path is None else tmp_path / "s.sqlite3")
    conv = store.create_conversation("t")["id"]
    run = store.create_run(conv, "m")["id"]
    return store, conv, run


def seed_skill(store):
    conn = store._connect()
    try:
        conn.execute("INSERT INTO skills(id,title,description,instructions,status,created_at,updated_at)"
                     " VALUES ('s1','Fix parsers','d','1. do it','draft','t','t')")
    finally:
        conn.close()
    return store.get_skill("s1")


def suite_for(names):
    """A real, valid suite whose tasks carry these names (the gate checks report coverage against it)."""
    base = next(task for task in SUITE["tasks"] if "easy" in task.get("tags", []))
    return {"name": "t", "tasks": [{**base, "name": name, "tags": ["easy"]} for name in names]}


def report(rates, name="p:m", repeat=3, extra=(), **settings):
    by_task = {task: {"graded_attempts": repeat, "attempts": repeat, "graded_pass": round(rate * repeat),
                      "false_completions": 0, "median_seconds": 1, "infra_failures": 0,
                      "candidate_exposed": repeat if extra else None,
                      "candidate_passes": round(rate * repeat) if extra else None} for task, rate in rates.items()}
    total = sum(v["graded_pass"] for v in by_task.values())
    return {"suite": "t", "repeat": repeat, "tasks": list(rates), "skills": True, "memories": True,
            "extra_skills": list(extra), **settings,
            "summary": [{"provider": "p", "model": "m", "graded_attempts": repeat * len(rates),
                         "attempts": repeat * len(rates), "graded_pass": total, "false_completions": 0,
                         "median_seconds": 1, "by_task": by_task, "infra_failures": 0,
                         "candidate_exposed": repeat * len(rates) if extra else None}]}


def run_gate(monkeypatch, store, before, after, repeat=3, **kw):
    seen = []

    async def fake(suite, targets, **options):
        seen.append(options.get("extra_skills"))
        extra = options.get("extra_skills")
        rates = {task["name"]: (after if extra else before)[task["name"]] for task in suite["tasks"]}
        return report(rates, repeat=options["repeat"], extra=[e["name"] for e in extra or ()])

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "s1", suite_for(before), "p:m", repeat=repeat, **kw))
    return result, seen


def test_a_passing_skill_waits_for_the_owner_and_the_result_persists(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)
    start = skill_hash(store.get_skill("s1"))
    result, seen = run_gate(monkeypatch, store, {"a": 0.0, "b": 1.0}, {"a": 1.0, "b": 1.0})
    assert result["decision"] == "passed" and seen[0] is None and seen[-1][0]["name"] == "Fix parsers"
    saved = store.get_skill("s1")
    assert saved["status"] == "draft" and store.list_skills(status="active") == []
    assert skill_test_passed(saved) and not skill_gate_valid(saved)
    gate = json.loads(saved["gate"])
    assert gate["decision"] == "passed" and gate["baseline_summary"] and gate["with_skill_summary"]
    assert gate["skill_hash"] == start and gate["passes_gained"] == 3 and gate["luck"] == 0.05
    approved = store.update_skill("s1", status="active", require_gate=True)
    assert skill_gate_valid(approved) and not skill_test_passed(approved)
    assert json.loads(store.get_skill("s1")["gate"])["approved_at"]
    assert [s["id"] for s in store.list_skills(status="active")] == ["s1"]


def test_gate_rejects_no_gain_and_regression(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)
    result, _ = run_gate(monkeypatch, store, {"a": 1.0, "b": 0.0}, {"a": 1.0, "b": 0.0})
    assert result["decision"] == "rejected" and store.get_skill("s1")["status"] == "rejected"
    assert store.list_skills(status="active") == []
    result, _ = run_gate(monkeypatch, store, {"a": 1.0, "b": 0.0}, {"a": 0.0, "b": 1.0})  # same rate, one regressed
    assert result["decision"] == "rejected"
    result, _ = run_gate(monkeypatch, store, {"a": 0.0, "b": 1.0}, {"a": 1.0, "b": 0.0}, max_regressions=1)
    assert result["decision"] == "rejected"  # gain is zero
    result, _ = run_gate(monkeypatch, store, {"a": 0.0, "b": 0.0, "c": 1.0}, {"a": 1.0, "b": 1.0, "c": 0.0})
    assert result["decision"] == "rejected" and "regressed" in result["reason"]
    result, _ = run_gate(monkeypatch, store, {"a": 0.0, "b": 0.0, "c": 1.0}, {"a": 1.0, "b": 1.0, "c": 0.0}, max_regressions=1,
                         max_luck=1)
    assert result["decision"] == "passed"


def test_gate_min_gain_and_cached_baseline(monkeypatch, tmp_path):
    store, _, _ = make_store()
    seed_skill(store)
    path = tmp_path / "base.json"
    path.write_text(json.dumps({**report({"a": 0.0, "b": 1.0}), "tasks_hash": _tasks_hash(suite_for("ab")["tasks"])}))
    calls = []

    async def fake(suite, targets, **options):
        calls.append(options.get("extra_skills"))
        return report({task["name"]: 1.0 for task in suite["tasks"]}, extra=["Fix parsers"])

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "Fix Parsers", suite_for("ab"), "p:m", repeat=3, baseline=path,
                                              min_gain=0.4))
    assert result["decision"] == "passed" and all(calls)  # +0.5; the without-skill run was not repeated
    result = asyncio.run(skillgate.gate_skill(store, "Fix Parsers", suite_for("ab"), "p:m", repeat=3, baseline=path,
                                              min_gain=0.5))
    assert result["decision"] == "inconclusive"  # +0.5 at best does not exceed 0.5
    # Manual activation still works after a rejection (the store does not enforce the gate; the API and CLI do).
    assert store.update_skill("s1", status="active")["status"] == "active"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.1, 1.0, 2, "0.1", True])
def test_gate_rejects_unusable_min_gain(monkeypatch, bad):
    store, _, _ = make_store()
    seed_skill(store)
    with pytest.raises(ValueError, match="min_gain"):
        run_gate(monkeypatch, store, {"a": 0.0}, {"a": 1.0}, min_gain=bad)
    assert store.get_skill("s1")["status"] == "draft"


def test_cli_rejects_unusable_min_gain(capsys):
    for bad in ("nan", "inf", "-0.5", "1", "x"):
        with pytest.raises(SystemExit):
            parser().parse_args(["skills", "gate", "s1", "--target", "p:m", "--min-gain", bad])
    assert parser().parse_args(["skills", "gate", "s1", "--target", "p:m", "--min-gain", "0.2"]).min_gain == 0.2
    assert parser().parse_args(["skills", "gate", "s1", "--target", "p:m"]).repeat == 5


def test_gate_needs_a_noise_margin_not_one_lucky_pass(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)
    # One task, repeat 5: 2/5 -> 3/5 is a gain of 0.2 but only one more pass.
    result, _ = run_gate(monkeypatch, store, {"a": 0.4}, {"a": 0.6}, repeat=5, max_luck=1)
    assert result["decision"] == "rejected" and "noise" in result["reason"]
    result, _ = run_gate(monkeypatch, store, {"a": 0.2}, {"a": 0.6}, repeat=5)  # two more passes: still a coin toss
    assert result["decision"] == "rejected" and "could be luck (26% chance" in result["reason"]
    store.update_skill("s1", status="paused")
    result, _ = run_gate(monkeypatch, store, {"a": 0.4}, {"a": 0.6}, repeat=5, min_extra_passes=1, max_luck=1)
    assert result["decision"] == "passed" and result["skill"]["status"] == "draft"


def test_ungraded_attempts_do_not_drop_out_of_the_pass_rate(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)

    async def fake(suite, targets, **options):
        extra = options.get("extra_skills")
        data = report({"a": 1.0 if extra else 0.0, "b": 1.0}, repeat=options["repeat"],
                      extra=[e["name"] for e in extra or ()])
        if extra:  # two of the six attempts could not be graded; the remaining four all pass
            row = data["summary"][0]
            row["graded_attempts"] -= 2
            row["by_task"]["a"]["graded_attempts"] -= 2
        return data

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "s1", suite_for("ab"), "p:m", repeat=3, jobs=6))
    assert result["decision"] == "rejected" and "did not grade all 6" in result["reason"]
    assert store.get_skill("s1")["status"] == "rejected"


@pytest.mark.parametrize("change,problem", [({"repeat": 2}, "repeat"), ({"tasks": ["a"]}, "task set"),
                                            ({"extra_skills": ["x"]}, "extra skills"),
                                            ({"skills": False}, "skills setting"), ({"summary": []}, "no results"),
                                            ({"tasks_hash": "x"}, "different contents"),
                                            ({"tasks_hash": None}, "does not record")])
def test_cached_baseline_must_measure_the_same_thing(monkeypatch, tmp_path, change, problem):
    store, _, _ = make_store()
    seed_skill(store)
    path = tmp_path / "base.json"
    path.write_text(json.dumps({**report({"a": 0.0, "b": 1.0}), "tasks_hash": _tasks_hash(suite_for("ab")["tasks"]),
                                **change}))

    async def fake(*args, **options):
        raise AssertionError("must not run")

    monkeypatch.setattr(skillgate, "evaluate", fake)
    with pytest.raises(ValueError, match=problem):
        asyncio.run(skillgate.gate_skill(store, "s1", suite_for("ab"), "p:m", repeat=3, baseline=path))
    assert store.get_skill("s1")["status"] == "draft"


@pytest.mark.parametrize("edit", [{"instructions": "1. something else"}, {"status": "paused"}])
def test_skill_changed_during_the_gate_is_not_activated(monkeypatch, edit):
    store, _, _ = make_store()
    seed_skill(store)

    async def fake(suite, targets, **options):
        if options.get("extra_skills"):
            store.update_skill("s1", **edit)  # the user edits or pauses it while the gate runs
        return report({"a": 1.0 if options.get("extra_skills") else 0.0}, repeat=options["repeat"])

    monkeypatch.setattr(skillgate, "evaluate", fake)
    with pytest.raises(ValueError, match="changed while the gate ran"):
        asyncio.run(skillgate.gate_skill(store, "s1", suite_for("a"), "p:m", repeat=3))
    saved = store.get_skill("s1")
    assert saved["status"] == edit.get("status", "draft") and not saved["gate"]


def test_set_skill_gate_is_compare_and_set():
    store, _, _ = make_store()
    seed_skill(store)
    before = skill_hash(store.get_skill("s1"))
    store.update_skill("s1", description="changed")
    with pytest.raises(ValueError):
        store.set_skill_gate("s1", "active", {"decision": "activated"}, expect_hash=before)
    with pytest.raises(ValueError):
        store.set_skill_gate("s1", "active", {"decision": "activated"}, expect_status="paused")
    assert store.get_skill("s1")["status"] == "draft"
    assert store.set_skill_gate("s1", "active", {"decision": "activated"}, expect_status="draft")["status"] == "active"


class Writer:
    def __init__(self, text=None, error=False):
        self.text, self.error = text, error

    async def complete(self, messages, tools=None, model=None):
        if self.error:
            raise RuntimeError("down")
        return {"content": self.text}


GOOD = json.dumps({"name": "Fix parser bugs", "description": "Repair a parser bug safely.",
                   "when_to_use": "A parser returns wrong output.",
                   "steps": ["Read the parser", "Write a failing test", "Fix and rerun tests"]})


def draft_for_episode():
    store, conv, run = make_store()
    store.record_episode(run, conv, "fix the parser", "done")
    episode = store.set_episode_outcome(run, "succeeded")
    return store, episode, propose_skill(store, episode)


def test_model_written_draft():
    store, episode, skill = draft_for_episode()
    assert skill["status"] == "draft" and skill["provenance"].startswith("deterministic")
    improved = asyncio.run(improve_draft(store, skill, episode, Writer(f"```json\n{GOOD}\n```")))
    assert improved["title"] == "Fix parser bugs" and improved["provenance"] == MODEL_PROVENANCE
    assert improved["status"] == "draft" and len(improved["instructions"]) <= 1500
    assert "1. Read the parser" in store.get_skill(skill["id"])["instructions"]


def test_learning_uses_only_successful_tool_results_before_applying_the_step_limit():
    from horizon.learning import _tool_steps

    store, _, run = make_store()
    failed = [
        ("nonzero", "failed", {"returncode": 2}),
        ("timeout", "failed", {"timed_out": True}),
        ("error", "failed", {"error": "failed"}),
        ("skipped", "skipped", {"returncode": 0}),
        ("unknown", "unknown", {"returncode": 0}),
        ("contradictory", "done", {"returncode": 9}),
    ]
    for index, (name, status, result) in enumerate(failed):
        call_id = f"bad-{index}"
        store.add_event(run, "tool_started", {"tool_call_id": call_id, "tool": name,
                                                "arguments": {"path": f"bad-{index}.py"}})
        store.add_event(run, "tool_result", {"tool_call_id": call_id, "tool": name, "status": status,
                                               "result": result})
    store.add_event(run, "tool_result", {"tool_call_id": "missing-start", "tool": "orphan", "status": "done",
                                           "result": {}})
    for index in range(9):
        call_id = f"good-{index}"
        store.add_event(run, "tool_started", {"tool_call_id": call_id, "tool": f"success{index}",
                                                "arguments": {"path": f"good-{index}.py"}})
        store.add_event(run, "tool_result", {"tool_call_id": call_id, "tool": f"success{index}",
                                               "status": "done", "result": {"returncode": 0}})

    steps = _tool_steps(store, {"run_id": run})
    assert len(steps) == 8
    assert [step.split()[1] for step in steps] == [f"success{index}" for index in range(8)]


@pytest.mark.parametrize("writer", [Writer(error=True), Writer("not json"), Writer(json.dumps({"name": "x"})),
                                    Writer(GOOD.replace("Read the parser", "password=hunter2hunter2")),
                                    Writer(json.dumps({"name": "n", "description": "d", "when_to_use": "w",
                                                       "steps": ["a" * 800, "b" * 800]}))])
def test_model_draft_falls_back(writer):
    store, episode, skill = draft_for_episode()
    assert asyncio.run(improve_draft(store, skill, episode, writer)) is None
    kept = store.get_skill(skill["id"])
    assert kept["instructions"] == skill["instructions"] and kept["provenance"].startswith("deterministic")


def test_cli_wiring(monkeypatch, tmp_path, capsys):
    args = parser().parse_args(["skills", "gate", "s1", "--target", "p:m", "--tags", "easy", "--repeat", "2",
                                "--jobs", "4", "--baseline", "b.json"])
    assert (args.group, args.action, args.skill, args.repeat, args.jobs) == ("skills", "gate", "s1", 2, 4)
    db = tmp_path / "s.sqlite3"
    seed_skill(Store(db))
    assert main(["skills", "list", "--db", str(db)]) == 0
    assert "draft" in capsys.readouterr().out

    async def fake_gate(store, skill, suite, target, **kw):
        assert (skill, target, kw["tags"], kw["repeat"]) == ("s1", "p:m", ["easy"], 5)
        return {"decision": "rejected", "reason": "no gain"}

    monkeypatch.setattr(skillgate, "gate_skill", fake_gate)
    assert main(["skills", "gate", "s1", "--target", "p:m", "--db", str(db)]) == 1
    assert "rejected: no gain" in capsys.readouterr().out


# ---- API: activation guard and background rewrite ----

def api_client(tmp_path, runtime_cls=None):
    from fastapi.testclient import TestClient
    from horizon.api import create_app
    from test_api import FakeRegistry, FakeRuntime
    database = tmp_path / "api.sqlite3"
    store = Store(database)
    runtime = (runtime_cls or FakeRuntime)(store)
    app = create_app(database, tmp_path / "workspace", registry=FakeRegistry(), runtime=runtime)
    return TestClient(app, base_url="http://127.0.0.1:8787"), store, runtime


def new_skill(store):
    return store.create_skill("Fix parsers", "d", "1. do it")["id"]


def test_api_refuses_to_activate_ungated_skills_unless_forced(tmp_path):
    client, store, _ = api_client(tmp_path)
    sid = new_skill(store)
    url = f"/api/skills/{sid}"
    for status in ("draft", "rejected"):
        store.update_skill(sid, status=status)
        refused = client.patch(url, json={"status": "active"})
        assert refused.status_code == 409 and "eval gate" in refused.json()["detail"]
        assert store.get_skill(sid)["status"] == status
    assert client.patch(url, json={"force": True}).status_code == 422
    assert client.patch(url, json={"status": "paused", "force": True}).status_code == 422
    assert client.patch(url, json={"status": "active", "force": "yes"}).status_code == 422
    forced = client.patch(url, json={"status": "active", "force": True}).json()["skill"]
    assert forced["status"] == "active"
    audit = json.loads(forced["gate"])
    assert audit["decision"] == "forced" and audit["previous_status"] == "rejected"
    assert audit["skill_hash"] == skill_hash(store.get_skill(sid))
    # Pausing and resuming an already-activated skill needs neither a gate nor force.
    assert client.patch(url, json={"status": "paused"}).status_code == 200
    assert client.patch(url, json={"status": "active"}).status_code == 200


def test_api_activates_a_gated_skill_only_for_the_gated_text(tmp_path):
    client, store, _ = api_client(tmp_path)
    sid = new_skill(store)
    url = f"/api/skills/{sid}"
    gate = {"decision": "activated", "skill_hash": skill_hash(store.get_skill(sid))}
    store.set_skill_gate(sid, "draft", gate)  # e.g. restored to draft after the gate passed
    assert client.patch(url, json={"status": "active"}).status_code == 200
    store.set_skill_gate(sid, "draft", gate)
    edited = client.patch(url, json={"status": "active", "instructions": "1. now different"})
    assert edited.status_code == 409  # the gate result belongs to the old text
    assert store.get_skill(sid)["status"] == "draft"
    store.set_skill_gate(sid, "rejected", {"decision": "rejected", "skill_hash": gate["skill_hash"]})
    assert client.patch(url, json={"status": "active"}).status_code == 409


def test_cli_activate_force_flag():
    import horizon.cli as cli
    calls = []

    class FakeClient:
        def call(self, method, path, body=None, **query):
            calls.append((method, path, body))
            return {}

    cli.dispatch(FakeClient(), cli.parser().parse_args(["skill", "activate", "s1", "--force"]))
    cli.dispatch(FakeClient(), cli.parser().parse_args(["skill", "activate", "s1"]))
    assert calls == [("PATCH", "skills/s1", {"status": "active", "force": True}),
                     ("PATCH", "skills/s1", {"status": "active"})]


def outcome_runtime(rewrite):
    class Runtime:
        def __init__(self, store):
            self.store, self.tasks = store, {}

        def record_outcome(self, run_id, outcome):
            episode = self.store.set_episode_outcome(run_id, outcome)
            return {"episode": episode, "skill": propose_skill(self.store, episode)}

        rewrite_draft = rewrite
    return Runtime


def completed_run(store):
    conv = store.create_conversation("t")["id"]
    run = store.create_run(conv, "m")["id"]
    store.update_run(run, "completed")
    store.record_episode(run, conv, "fix the parser", "done")
    return run


@pytest.mark.parametrize("failure", [None, RuntimeError("model down")])
def test_thumbs_up_does_not_wait_for_the_model_rewrite(tmp_path, failure):
    import time
    started = []

    async def rewrite(self, run_id, skill):
        started.append(skill["id"])
        if failure:
            raise failure
        await asyncio.sleep(30)  # a slow model; the request must not wait for it

    client, store, _ = api_client(tmp_path, outcome_runtime(rewrite))
    run = completed_run(store)
    with client:
        began = time.monotonic()
        response = client.post(f"/api/runs/{run}/outcome", json={"outcome": "succeeded"})
        assert response.status_code == 200 and time.monotonic() - began < 5
        assert response.json()["skill"]["status"] == "draft"
        time.sleep(0.3)
        assert started == [response.json()["skill"]["id"]]
    # Leaving the context cancelled the pending rewrite instead of hanging shutdown.


def test_background_rewrite_times_out_quietly(tmp_path, monkeypatch, caplog):
    import horizon.api as api
    import time
    monkeypatch.setattr(api, "REWRITE_SECONDS", 0.1)

    async def rewrite(self, run_id, skill):
        await asyncio.sleep(30)

    client, store, _ = api_client(tmp_path, outcome_runtime(rewrite))
    run = completed_run(store)
    with caplog.at_level("WARNING", logger="horizon.api"), client:
        assert client.post(f"/api/runs/{run}/outcome", json={"outcome": "succeeded"}).status_code == 200
        time.sleep(0.5)
    assert any("rewrite failed" in record.message and "TimeoutError" in record.message for record in caplog.records)


def test_a_rewrite_never_overwrites_edits_made_meanwhile():
    store, episode, skill = draft_for_episode()
    store.update_skill(skill["id"], instructions="1. my own careful edit")
    assert asyncio.run(improve_draft(store, skill, episode, Writer(GOOD))) is None
    assert store.get_skill(skill["id"])["instructions"] == "1. my own careful edit"


# ---- edits and resumes cannot bypass the gate ----

def _gated_active(client, store):
    sid = new_skill(store)
    store.set_skill_gate(sid, "active", {"decision": "activated", "skill_hash": skill_hash(store.get_skill(sid))})
    return sid, f"/api/skills/{sid}"


def test_editing_an_active_or_paused_skill_returns_it_to_draft_and_clears_the_gate(tmp_path):
    client, store, _ = api_client(tmp_path)
    for status in ("active", "paused"):
        sid, url = _gated_active(client, store)
        store.update_skill(sid, status=status)
        for field in ("title", "description", "instructions"):
            sid2, url2 = _gated_active(client, store)
            store.update_skill(sid2, status=status)
            assert client.patch(url2, json={field: "something different"}).status_code == 200
            skill = store.get_skill(sid2)
            assert skill["status"] == "draft" and skill["gate"] is None, (status, field)
            assert client.patch(url2, json={"status": "active"}).status_code == 409


def test_paused_to_active_requires_a_gate_for_the_current_text(tmp_path):
    client, store, _ = api_client(tmp_path)
    sid = new_skill(store)
    store.update_skill(sid, status="paused")  # no gate record at all
    url = f"/api/skills/{sid}"
    assert client.patch(url, json={"status": "active"}).status_code == 409
    # A stale record (for other text) is refused too, and an edit in the same request does not slip through.
    store.set_skill_gate(sid, "paused", {"decision": "activated", "skill_hash": "0" * 64})
    assert client.patch(url, json={"status": "active"}).status_code == 409
    store.set_skill_gate(sid, "paused", {"decision": "activated", "skill_hash": skill_hash(store.get_skill(sid))})
    assert client.patch(url, json={"status": "active", "title": "other"}).status_code == 409
    assert client.patch(url, json={"status": "active"}).status_code == 200


def test_runtime_indexes_every_active_skill_without_loading_instructions(tmp_path):
    from horizon.builtin import BLOCKER_RECOVERY_SKILL, CLI_SKILL
    from horizon.runtime import Runtime

    class IndexedStore:
        def list_skills(self, status=None):
            from horizon.store import skill_hash
            assert status == "active"
            skills = [{"id": f"s{index}", "title": f"Skill {index}",
                       "description": f"Short description {index}", "instructions": "x" * 9000,
                       "status": "active"} for index in range(5)]
            for skill in skills:
                skill["gate"] = {"decision": "legacy", "skill_hash": skill_hash(skill)}
            return skills

    runtime = Runtime.__new__(Runtime)
    runtime.store = IndexedStore()
    indexed = runtime._snapshot_skill_index()

    assert len(indexed) == 7
    assert {item["id"] for item in indexed} == {"s0", "s1", "s2", "s3", "s4",
                                                 CLI_SKILL["id"], BLOCKER_RECOVERY_SKILL["id"]}
    assert all("instructions" not in item for item in indexed)
    assert all(item["description"] for item in indexed)


def test_runtime_skips_active_skills_whose_gate_hash_is_stale_but_keeps_legacy_ones(tmp_path):
    from horizon.store import skill_gate_valid
    store, _, _ = make_store(tmp_path)
    legacy = store.create_skill("Legacy", "d", "text")["id"]
    paused = store.create_skill("Paused", "d", "text")["id"]
    store.update_skill(legacy, status="active")
    store.update_skill(paused, status="active")
    store.update_skill(paused, status="paused")
    assert not skill_gate_valid(store.get_skill(legacy))  # a missing gate record is invalid at runtime
    conn = store._connect()
    conn.execute("PRAGMA user_version = 0")  # as in a database from before the gate feature existed
    conn.close()
    store = Store(tmp_path / "s.sqlite3")  # opening it migrates active and paused skills to an explicit legacy gate
    assert json.loads(store.get_skill(legacy)["gate"])["decision"] == "legacy"
    assert skill_gate_valid(store.get_skill(legacy)) and skill_gate_valid(store.get_skill(paused))
    gated = store.create_skill("Gated", "d", "text")["id"]
    store.set_skill_gate(gated, "active", {"decision": "activated", "skill_hash": skill_hash(store.get_skill(gated))})
    assert skill_gate_valid(store.get_skill(gated))
    stale = store.create_skill("Stale", "d", "text")["id"]
    store.set_skill_gate(stale, "active", {"decision": "activated", "skill_hash": "f" * 64})
    assert not skill_gate_valid(store.get_skill(stale))
    # A direct text edit to an active skill drops it to draft, so it cannot stay active with a stale gate.
    store.update_skill(gated, instructions="new text")
    assert store.get_skill(gated)["status"] == "draft"

    from horizon.runtime import Runtime
    runtime = Runtime.__new__(Runtime)
    runtime.store = store
    store.update_skill(stale, status="active")
    selected = runtime._snapshot_skill_index()
    assert {item["id"] for item in selected if item["id"] not in {"horizon-cli", "blocker-recovery"}} == {legacy}
    assert {"horizon-cli", "blocker-recovery"} <= {item["id"] for item in selected}


def test_skills_table_rebuild_keeps_provenance_and_gate(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    Store(path)
    conn = sqlite3.connect(path)
    conn.executescript("""
        DROP TABLE IF EXISTS skills_fts;
        DROP TABLE skills;
        CREATE TABLE skills (id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
            instructions TEXT NOT NULL, evidence_episode_id TEXT,
            status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'paused')),
            success_count INTEGER NOT NULL DEFAULT 0, failure_count INTEGER NOT NULL DEFAULT 0,
            last_used_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, provenance TEXT, gate TEXT);
        INSERT INTO skills(id,title,description,instructions,status,created_at,updated_at,provenance,gate)
        VALUES ('s','t','d','i','active','c','u','deterministic','{"decision": "forced"}');
    """)
    conn.commit()
    conn.close()
    skill = Store(path).get_skill("s")
    assert skill["provenance"] == "deterministic" and skill["gate"] == '{"decision": "forced"}'


def test_require_gate_checks_inside_the_write_and_legacy_paused_skill_resumes(tmp_path):
    store, _, _ = make_store(tmp_path)
    ident = store.create_skill("T", "d", "text")["id"]
    with pytest.raises(ValueError):
        store.update_skill(ident, status="active", require_gate=True)
    assert store.get_skill(ident)["status"] == "draft"
    store.set_skill_gate(ident, "draft", {"decision": "legacy", "skill_hash": skill_hash(store.get_skill(ident))})
    with pytest.raises(ValueError):  # text changed in the same call: the old record no longer matches
        store.update_skill(ident, instructions="other", status="active", require_gate=True)
    assert store.get_skill(ident)["instructions"] == "text"
    assert store.update_skill(ident, status="active", require_gate=True)["status"] == "active"


def test_legacy_migration_runs_once_and_later_ungated_skills_stay_invalid(tmp_path):
    from horizon.store import skill_gate_valid
    store, _, _ = make_store(tmp_path)
    later = store.create_skill("Later", "d", "text")["id"]
    store.update_skill(later, status="active")  # active without a gate record
    store = Store(tmp_path / "s.sqlite3")
    store = Store(tmp_path / "s.sqlite3")
    assert store.get_skill(later)["gate"] is None and not skill_gate_valid(store.get_skill(later))


def test_concurrent_openers_do_not_erase_gate_and_provenance(tmp_path):
    import sqlite3
    import threading
    path = tmp_path / "old.sqlite3"
    Store(path)
    conn = sqlite3.connect(path)
    conn.executescript("""
        DROP TABLE IF EXISTS skills_fts;
        DROP TABLE skills;
        CREATE TABLE skills (id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
            instructions TEXT NOT NULL, evidence_episode_id TEXT,
            status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'paused')),
            success_count INTEGER NOT NULL DEFAULT 0, failure_count INTEGER NOT NULL DEFAULT 0,
            last_used_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, provenance TEXT, gate TEXT);
        INSERT INTO skills(id,title,description,instructions,status,created_at,updated_at,provenance,gate)
        VALUES ('s','t','d','i','paused','c','u','deterministic','{"decision": "forced"}');
    """)
    conn.commit()
    conn.close()
    errors = []

    def opener():
        try:
            Store(path)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
    threads = [threading.Thread(target=opener) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    skill = Store(path).get_skill("s")
    assert not errors and skill["provenance"] == "deterministic" and skill["gate"] == '{"decision": "forced"}'


def test_only_attempts_that_loaded_the_skill_count_as_its_gain(monkeypatch):
    monkeypatch.setattr(skillgate, "INFRA_RETRY_SECONDS", 0)
    for passes, decision in ((3, "passed"), (0, "inconclusive")):
        store, _, _ = make_store()
        seed_skill(store)

        async def fake(suite, targets, _passes=passes, **options):
            extra = options.get("extra_skills")
            data = report({"a": 1.0 if extra else 0.0}, repeat=options["repeat"], extra=[e["name"] for e in extra or ()])
            if extra:
                data["summary"][0]["by_task"]["a"].update(candidate_exposed=3, candidate_passes=_passes)
            return data
        monkeypatch.setattr(skillgate, "evaluate", fake)
        gate = asyncio.run(skillgate.gate_skill(store, "s1", suite_for("a"), "p:m", repeat=3))
        assert gate["decision"] == decision, gate["reason"]


def test_gate_is_inconclusive_on_infrastructure_failures_or_no_exposure(monkeypatch):
    monkeypatch.setattr(skillgate, "INFRA_RETRY_SECONDS", 0)
    for key, value, word in (("infra_failures", 1, "infrastructure"), ("candidate_exposed", 0, "never saw")):
        store, _, _ = make_store()
        seed_skill(store)

        async def fake(suite, targets, _key=key, _value=value, **options):
            extra = options.get("extra_skills")
            data = report({"a": 1.0 if extra else 0.0}, repeat=options["repeat"], extra=[e["name"] for e in extra or ()])
            if extra:
                data["summary"][0]["by_task"]["a"][_key] = _value
            return data
        monkeypatch.setattr(skillgate, "evaluate", fake)
        result = asyncio.run(skillgate.gate_skill(store, "s1", suite_for("a"), "p:m", repeat=3))
        assert result["decision"] == "inconclusive" and word in result["reason"]
        assert store.get_skill("s1")["status"] == "draft"


def test_gain_threshold_uses_raw_counts_not_rounded_rates():
    comparison = {"models": [{"model": "p:m", "change": 0.0, "comparable": True, "raw_before": (1, 3),
                              "raw_after": (2, 3), "pass_rate_before": 0.333, "pass_rate_after": 0.667,
                              "regressed": []}]}
    assert skillgate.decide(comparison, "p:m", min_gain=0.333)[0] is True  # 1/3 gain, exactly above 0.333
    assert skillgate.decide(comparison, "p:m", min_gain=0.34)[0] is False
    none = {"models": [{**comparison["models"][0], "comparable": False, "change": None}]}
    assert skillgate.decide(none, "p:m")[0] is False


def test_skills_group_rejects_url(capsys):
    assert main(["--url", "http://example.invalid", "skills", "list"]) == 2
    assert "--db" in capsys.readouterr().err


def test_retried_thumbs_up_does_not_queue_a_rewrite_of_an_existing_draft(tmp_path):
    from horizon.runtime import Runtime
    store, conv, run = make_store(tmp_path)
    store.record_episode(run, conv, "fix the parser", "done")
    runtime = Runtime.__new__(Runtime)
    import threading
    runtime.store, runtime.ledger, runtime._outcome_lock = store, None, threading.RLock()
    runtime._event = lambda *a, **k: None
    runtime._skills_for_run = lambda _run: []
    first = runtime.record_outcome(run, "succeeded")
    second = runtime.record_outcome(run, "succeeded")
    assert first["draft_created"] is True and second["draft_created"] is False


def test_the_skill_writer_sees_rules_at_the_end_of_a_long_task_and_must_copy_them():
    store, conv, run = make_store()
    store.record_episode(run, conv, "Fix the export. " * 100 + "Dates are written YYYY/MM/DD.", "done")
    episode = store.set_episode_outcome(run, "succeeded")
    sent = []

    class Recorder(Writer):
        async def complete(self, messages, tools=None, model=None):
            sent.extend(message["content"] for message in messages)
            return await super().complete(messages, tools, model)

    assert asyncio.run(improve_draft(store, propose_skill(store, episode), episode, Recorder(GOOD)))
    assert "copy it exactly" in sent[0] and "YYYY/MM/DD" in sent[1]


def test_a_gain_on_tasks_that_never_loaded_the_skill_proves_nothing(monkeypatch):
    store, *_ = make_store()
    seed_skill(store)

    async def fake(suite, targets, **options):
        extra = options.get("extra_skills")
        found = report({task["name"]: 1 if extra and task["name"] == "a" else 0 for task in suite["tasks"]},
                       repeat=options["repeat"], extra=[item["name"] for item in extra or ()])
        if extra and "a" in found["summary"][0]["by_task"]:
            found["summary"][0]["by_task"]["a"]["candidate_exposed"] = 0
        return found
    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "s1", suite_for("ab"), "p:m", repeat=3))
    assert "never loaded the skill" in json.dumps(result) and store.get_skill("s1")["status"] == "draft"
