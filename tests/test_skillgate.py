import asyncio
import json

import pytest

from horizon import skillgate
from horizon.cli import main, parser
from horizon.evaluation import load_suite
from horizon.learning import MODEL_PROVENANCE, improve_draft, propose_skill
from horizon.store import Store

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


def report(rates, name="p:m"):
    by_task = {task: {"graded_attempts": 3, "graded_pass": int(rate * 3), "false_completions": 0,
                      "median_seconds": 1} for task, rate in rates.items()}
    total = sum(v["graded_pass"] for v in by_task.values())
    return {"suite": "t", "summary": [{"provider": "p", "model": "m", "graded_attempts": 3 * len(rates),
                                        "graded_pass": total, "false_completions": 0, "median_seconds": 1,
                                        "by_task": by_task}]}


def run_gate(monkeypatch, store, before, after, **kw):
    seen = []

    async def fake(suite, targets, **options):
        seen.append(options.get("extra_skills"))
        return report(after if options.get("extra_skills") else before)

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "s1", SUITE, "p:m", repeat=3, **kw))
    return result, seen


def test_gate_activates_on_gain_and_persists(monkeypatch):
    store, _, _ = make_store()
    seed_skill(store)
    result, seen = run_gate(monkeypatch, store, {"a": 0.0, "b": 1.0}, {"a": 1.0, "b": 1.0})
    assert result["decision"] == "activated" and seen[0] is None and seen[1][0]["name"] == "Fix parsers"
    saved = store.get_skill("s1")
    assert saved["status"] == "active"
    gate = json.loads(saved["gate"])
    assert gate["decision"] == "activated" and gate["baseline_summary"] and gate["with_skill_summary"]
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
        return report({"a": 1.0, "b": 1.0})

    monkeypatch.setattr(skillgate, "evaluate", fake)
    result = asyncio.run(skillgate.gate_skill(store, "Fix Parsers", SUITE, "p:m", baseline=path, min_gain=0.5))
    assert len(calls) == 1 and result["decision"] == "rejected"  # +0.333 does not exceed 0.5
    # Manual activation still works after a rejection.
    assert store.update_skill("s1", status="active")["status"] == "active"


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
        assert (skill, target, kw["tags"], kw["repeat"]) == ("s1", "p:m", ["easy"], 3)
        return {"decision": "rejected", "reason": "no gain"}

    monkeypatch.setattr(skillgate, "gate_skill", fake_gate)
    assert main(["skills", "gate", "s1", "--target", "p:m", "--db", str(db)]) == 1
    assert "rejected: no gain" in capsys.readouterr().out
