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
    assert ledger.renew("worker-a") == 1 and ledger.renew("worker-b") == 0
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
    # A small known window lowers the budget below the character default.
    assert runtime._context_budget("r", plain, Window(4000)) == 12000
    explicit = {"budgets": budgets_for("chat", {"context_tokens": 100_000})}
    assert runtime._context_budget("r", explicit) == 300_000
    assert runtime._context_budget("r", explicit, Window(7168)) == 21504
    # Once the provider reports prompt tokens, the measured ratio replaces the estimate.
    messages = [{"role": "user", "content": "x" * 4000}]
    runtime._learn_token_ratio("r", messages, {"usage": {"prompt_tokens": 1000}})
    assert 4.0 <= runtime._chars_per_token["r"] <= 4.1
    assert runtime._context_budget("r", explicit, Window(7168)) == int(7168 * runtime._chars_per_token["r"])
    runtime._learn_token_ratio("r", messages, {"usage": {"prompt_tokens": 10}})  # Too small to trust.
    assert 4.0 <= runtime._chars_per_token["r"] <= 4.1


def test_runtime_runs_hold_a_lease_until_they_finish(tmp_path):
    from fastapi.testclient import TestClient
    from test_ade import application, finish, start
    app = application(tmp_path, ScriptedProvider(lambda *_: text("done")))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        run = start(client)
        assert finish(client, run)["run"]["status"] in ("completed", "incomplete")
        with app.state.store._connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM run_leases WHERE run_id=?", (run,)).fetchone()[0] == 0
