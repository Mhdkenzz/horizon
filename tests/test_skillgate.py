import asyncio
import json

import pytest

from horizon import skillgate
from horizon.cli import main, parser
from horizon.evaluation import load_suite
from horizon.learning import MODEL_PROVENANCE, improve_draft, propose_skill
from horizon.store import Store, skill_hash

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
                      "false_completions": 0, "median_seconds": 1} for task, rate in rates.items()}
    total = sum(v["graded_pass"] for v in by_task.values())
    return {"suite": "t", "repeat": repeat, "tasks": list(rates), "skills": True, "memories": True,
            "extra_skills": list(extra), **settings,
            "summary": [{"provider": "p", "model": "m", "graded_attempts": repeat * len(rates),
                         "attempts": repeat * len(rates), "graded_pass": total, "false_completions": 0,
                         "median_seconds": 1, "by_task": by_task}]}


def run_gate(monkeypatch, store, before, after, repeat=3, **kw):
    seen = []

    async def fake(suite, targets, **options):
        seen.append(options.get("extra_skills"))
        extra = options.get("extra_skills")
        return report(after if extra else before, repeat=options["repeat"], extra=[e["name"] for e in extra or ()])

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "s1", suite_for(before), "p:m", repeat=repeat, **kw))
    return result, seen


def test_gate_activates_on_gain_and_persists(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)
    start = skill_hash(store.get_skill("s1"))
    result, seen = run_gate(monkeypatch, store, {"a": 0.0, "b": 1.0}, {"a": 1.0, "b": 1.0})
    assert result["decision"] == "activated" and seen[0] is None and seen[1][0]["name"] == "Fix parsers"
    saved = store.get_skill("s1")
    assert saved["status"] == "active"
    gate = json.loads(saved["gate"])
    assert gate["decision"] == "activated" and gate["baseline_summary"] and gate["with_skill_summary"]
    assert gate["skill_hash"] == start and gate["passes_gained"] == 3
    assert [s["id"] for s in store.search_skills("parsers")] == ["s1"]


def test_gate_rejects_no_gain_and_regression(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)
    result, _ = run_gate(monkeypatch, store, {"a": 1.0, "b": 0.0}, {"a": 1.0, "b": 0.0})
    assert result["decision"] == "rejected" and store.get_skill("s1")["status"] == "rejected"
    assert store.search_skills("parsers") == []
    result, _ = run_gate(monkeypatch, store, {"a": 1.0, "b": 0.0}, {"a": 0.0, "b": 1.0})  # same rate, one regressed
    assert result["decision"] == "rejected"
    result, _ = run_gate(monkeypatch, store, {"a": 0.0, "b": 1.0}, {"a": 1.0, "b": 0.0}, max_regressions=1)
    assert result["decision"] == "rejected"  # gain is zero
    result, _ = run_gate(monkeypatch, store, {"a": 0.0, "b": 0.0, "c": 1.0}, {"a": 1.0, "b": 1.0, "c": 0.0})
    assert result["decision"] == "rejected" and "regressed" in result["reason"]
    result, _ = run_gate(monkeypatch, store, {"a": 0.0, "b": 0.0, "c": 1.0}, {"a": 1.0, "b": 1.0, "c": 0.0}, max_regressions=1)
    assert result["decision"] == "activated"


def test_gate_min_gain_and_cached_baseline(monkeypatch, tmp_path):
    store, _, _ = make_store()
    seed_skill(store)
    path = tmp_path / "base.json"
    path.write_text(json.dumps(report({"a": 0.0, "b": 1.0})))
    calls = []

    async def fake(suite, targets, **options):
        calls.append(options.get("extra_skills"))
        return report({"a": 1.0, "b": 1.0}, extra=["Fix parsers"])

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "Fix Parsers", suite_for("ab"), "p:m", repeat=3, baseline=path,
                                              min_gain=0.5))
    assert len(calls) == 1 and result["decision"] == "rejected"  # +0.333 does not exceed 0.5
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
    result, _ = run_gate(monkeypatch, store, {"a": 0.4}, {"a": 0.6}, repeat=5)
    assert result["decision"] == "rejected" and "noise" in result["reason"]
    result, _ = run_gate(monkeypatch, store, {"a": 0.4}, {"a": 0.8}, repeat=5)  # two more passes
    assert result["decision"] == "activated"
    store.update_skill("s1", status="paused")
    result, _ = run_gate(monkeypatch, store, {"a": 0.4}, {"a": 0.6}, repeat=5, min_extra_passes=1)
    assert result["decision"] == "activated"


def test_ungraded_attempts_do_not_drop_out_of_the_pass_rate(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)

    async def fake(suite, targets, **options):
        extra = options.get("extra_skills")
        data = report({"a": 1.0 if extra else 0.0, "b": 1.0}, repeat=options["repeat"])
        if extra:  # two of the six attempts could not be graded; the remaining four all pass
            row = data["summary"][0]
            row["graded_attempts"] -= 2
            row["by_task"]["a"]["graded_attempts"] -= 2
        return data

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "s1", suite_for("ab"), "p:m", repeat=3))
    assert result["decision"] == "rejected" and "did not grade all 6" in result["reason"]
    assert store.get_skill("s1")["status"] == "rejected"


@pytest.mark.parametrize("change,problem", [({"repeat": 2}, "repeat"), ({"tasks": ["a"]}, "task set"),
                                            ({"extra_skills": ["x"]}, "extra skills"),
                                            ({"skills": False}, "skills setting"), ({"summary": []}, "no results")])
def test_cached_baseline_must_measure_the_same_thing(monkeypatch, tmp_path, change, problem):
    store, _, _ = make_store()
    seed_skill(store)
    path = tmp_path / "base.json"
    path.write_text(json.dumps({**report({"a": 0.0, "b": 1.0}), **change}))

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


def test_gate_refuses_a_target_that_cannot_load_skills(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)

    class Profile:
        tools_allow = ("read_file", "apply_patch")

    class Registry:
        codex = None

        def resolve(self, provider, model):
            return type("P", (), {"profile": Profile()})()

    async def fake(*args, **options):
        raise AssertionError("must not run")

    monkeypatch.setattr(skillgate, "evaluate", fake)
    with pytest.raises(ValueError, match="load_skill"):
        asyncio.run(skillgate.gate_skill(store, "s1", suite_for("a"), "p:m", registry=Registry()))
    Profile.tools_allow = ("read_file", "load_skill")

    async def ok(suite, targets, **options):
        return report({"a": 1.0 if options.get("extra_skills") else 0.0}, repeat=options["repeat"])

    monkeypatch.setattr(skillgate, "evaluate", ok)
    assert asyncio.run(skillgate.gate_skill(store, "s1", suite_for("a"), "p:m", registry=Registry(),
                                            repeat=3))["decision"] == "activated"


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
