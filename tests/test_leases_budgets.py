import time

import pytest

from horizon.ledger import Ledger, budgets_for
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox

from test_ade import ScriptedProvider, text


def make(tmp_path):
    store = Store(tmp_path / "l.sqlite")
    return store, Ledger(store), store.create_conversation()["id"]


def test_recovery_spares_runs_with_a_live_lease(tmp_path):
    store, ledger, conversation = make(tmp_path)
    live = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, owner="worker-a")["id"]
    other = store.create_conversation()["id"]
    orphan = ledger.start(other, "ollama", "m", "chat", "goal", {})["id"]
    assert ledger.recover() == 1
    assert store.get_run(live)["status"] == "running" and store.get_run(orphan)["status"] == "interrupted"
    assert ledger.recover(now=time.time() + 3600) == 1
    assert store.get_run(live)["status"] == "interrupted"


def test_leases_are_exclusive_renewable_and_released(tmp_path):
    store, ledger, conversation = make(tmp_path)
    run = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, owner="worker-a")["id"]
    with pytest.raises(RuntimeError, match="Another worker"):
        ledger.lease(run, "worker-b")
    assert ledger.renew("worker-a") == ({run}, set()) and ledger.renew("worker-b") == (set(), set())
    assert ledger.request_cancel(run) and ledger.renew("worker-a") == ({run}, {run})
    ledger.finish(run, "completed")
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_leases").fetchone()[0] == 0


def test_context_tokens_budget_is_validated():
    assert budgets_for("chat", {"context_tokens": 32000})["context_tokens"] == 32000
    with pytest.raises(ValueError):
        budgets_for("chat", {"context_tokens": 10})


class Window:
    def __init__(self, tokens):
        self.prompt_tokens = tokens


def test_context_budget_follows_provider_window_and_measured_ratio(tmp_path):
    store, _, _ = make(tmp_path)
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()))
    plain = {"budgets": budgets_for("chat", {})}
    assert runtime._context_budget("r", plain) == 24000
    # A small known window lowers the budget below the character default; tool schemas come out of it.
    assert runtime._context_budget("r", plain, Window(4000)) == 12000
    assert runtime._context_budget("r", plain, Window(4000), reserved=3000) == 9000
    explicit = {"budgets": budgets_for("chat", {"context_tokens": 100_000})}
    assert runtime._context_budget("r", explicit) == 300_000
    assert runtime._context_budget("r", explicit, Window(7168)) == 21504
    # Substantial reported prompts move the ratio halfway toward the measurement, within 2.5 to 6.
    messages = [{"role": "user", "content": "x" * 8000}]
    runtime._learn_token_ratio("r", messages, {"usage": {"prompt_tokens": 2000}})
    assert 3.4 < runtime._chars_per_token["r"] < 3.6
    before = runtime._chars_per_token["r"]
    runtime._learn_token_ratio("r", messages, {"usage": {"prompt_tokens": 100}})  # Too small to trust.
    assert runtime._chars_per_token["r"] == before
    runtime._learn_token_ratio("r", [{"role": "user", "content": "x" * 600}], {"usage": {"prompt_tokens": 600}})
    assert runtime._chars_per_token["r"] >= 2.5


def test_misconfigured_openai_window_is_rejected():
    from horizon.providers import Provider
    env = {"OPENAI_MODEL": "m", "OPENAI_API_KEY": "k", "OPENAI_CONTEXT_TOKENS": "4096", "OPENAI_MAX_TOKENS": "4000"}
    with pytest.raises(ValueError, match="room for the prompt"):
        Provider("openai", env=env)
    env["OPENAI_MAX_TOKENS"] = "oops"
    assert Provider("openai", env=env).prompt_tokens == 4096 - 1024


def test_recovery_loses_to_a_renewal_that_lands_after_its_scan(tmp_path, monkeypatch):
    store, ledger, conversation = make(tmp_path)
    run = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, owner="worker-a")["id"]
    with store._connection() as conn:
        conn.execute("UPDATE run_leases SET expires_at=0")
    real_finish = ledger.finish
    def renew_first(*args, **kwargs):
        ledger.renew("worker-a")  # Worker A renews between B's scan and B's interruption.
        return real_finish(*args, **kwargs)
    monkeypatch.setattr(ledger, "finish", renew_first)
    assert ledger.recover() == 0 and store.get_run(run)["status"] == "running"


def test_a_worker_that_lost_its_run_cannot_record_steps(tmp_path):
    from horizon.ledger import RunInactive
    store, ledger, conversation = make(tmp_path)
    run = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, owner="worker-a")["id"]
    assert ledger.recover(now=time.time() + 3600, exclude_owner="worker-b") == 1
    with pytest.raises(RunInactive):
        ledger.begin_step(run, "tool", "write_file", None, {}, mutates=True)
    with pytest.raises(RunInactive):
        ledger.lease(run, "worker-a")


def test_recovery_skips_the_callers_own_runs(tmp_path):
    store, ledger, conversation = make(tmp_path)
    run = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, owner="worker-a")["id"]
    assert ledger.recover(now=time.time() + 3600, exclude_owner="worker-a") == 0
    assert store.get_run(run)["status"] == "running"


def test_resume_from_a_stale_parent_is_refused_at_start(tmp_path):
    store, ledger, conversation = make(tmp_path)
    first = ledger.start(conversation, "ollama", "m", "chat", "goal", {})["id"]
    ledger.finish(first, "incomplete")
    child = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, parent_id=first)["id"]
    ledger.finish(child, "incomplete")
    with pytest.raises(ValueError, match="latest run"):
        ledger.start(conversation, "ollama", "m", "chat", "goal", {}, parent_id=first)


def test_runtime_runs_hold_a_lease_until_they_finish(tmp_path):
    from fastapi.testclient import TestClient
    from test_ade import application, finish, start
    app = application(tmp_path, ScriptedProvider(lambda *_: text("done")))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        run = start(client)
        assert finish(client, run)["run"]["status"] in ("completed", "incomplete")
        with app.state.store._connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM run_leases WHERE run_id=?", (run,)).fetchone()[0] == 0
