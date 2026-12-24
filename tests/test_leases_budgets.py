import json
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
    assert ledger.stop(run) == "requested" and ledger.renew("worker-a") == ({run}, {run})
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


def test_heartbeat_spares_runs_started_while_it_renewed(tmp_path):
    import asyncio
    store, ledger, conversation = make(tmp_path)
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text("done")))
    ledger = runtime.ledger

    async def scenario():
        old = asyncio.create_task(asyncio.sleep(30))
        runtime.tasks["old-run"] = old
        late = asyncio.create_task(asyncio.sleep(30))
        def renew(owner, seconds=30):
            runtime.tasks["late-run"] = late  # Started after renewal looked, so absent from its result.
            return {"old-run"}, set()
        ledger.renew = renew
        cancelled = []
        runtime.cancel = lambda run_id: cancelled.append(run_id) or True
        heartbeat = asyncio.create_task(runtime._renew_leases())
        await asyncio.sleep(0.05)
        heartbeat.cancel()
        old.cancel(); late.cancel()
        await asyncio.gather(heartbeat, old, late, return_exceptions=True)
        return cancelled
    assert asyncio.run(scenario()) == []


def test_watcher_recovers_this_workers_orphaned_runs(tmp_path):
    store, ledger, conversation = make(tmp_path)
    orphan = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, owner="me")["id"]
    other = store.create_conversation()["id"]
    alive = ledger.start(other, "ollama", "m", "chat", "goal", {}, owner="me")["id"]
    later = time.time() + 3600
    assert ledger.recover(now=later, exclude_runs={alive}) == 1
    assert store.get_run(orphan)["status"] == "interrupted" and store.get_run(alive)["status"] == "running"


def test_windows_too_small_for_the_tools_stop_the_run(tmp_path):
    from horizon.providers import ProviderLimit
    store, _, _ = make(tmp_path)
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()))
    plain = {"budgets": budgets_for("chat", {})}
    with pytest.raises(ProviderLimit):
        runtime._context_budget("r", plain, Window(1024), reserved=2000)
    from horizon.providers import Provider
    env = {"OPENAI_MODEL": "m", "OPENAI_API_KEY": "k", "OPENAI_CONTEXT_TOKENS": "9500", "OPENAI_MAX_TOKENS": "9000"}
    assert Provider("openai", env=env).prompt_tokens == 9500 - 8192  # Output is clamped as requests clamp it.


def test_newest_tool_result_survives_a_long_user_turn():
    from horizon.runtime import _bound_protocol_messages
    call = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
            "function": {"name": "read_file", "arguments": "{}"}}]}
    result = {"role": "tool", "tool_call_id": "c1", "content": "RESULT " + "r" * 3000}
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u" * 50_000}, call, result]
    bounded = _bound_protocol_messages(messages, 10_000)
    assert [item["role"] for item in bounded] == ["system", "user", "assistant", "tool"]
    assert bounded[-1]["content"].startswith("RESULT")
    long_history = [{"role": "system", "content": "s"}] + [
        {"role": "user" if index % 2 == 0 else "assistant", "content": f"m{index}"} for index in range(60)]
    assert len(_bound_protocol_messages(long_history, 200_000)) == 61


def test_renewal_leaves_runs_that_are_not_executing_to_expire(tmp_path):
    store, ledger, conversation = make(tmp_path)
    alive = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, owner="me")["id"]
    other = store.create_conversation()["id"]
    orphan = ledger.start(other, "ollama", "m", "chat", "goal", {}, owner="me")["id"]
    with store._connection() as conn:
        conn.execute("UPDATE run_leases SET expires_at=0")
    held, _ = ledger.renew("me", run_ids=[alive])
    assert alive in held
    assert ledger.recover(exclude_runs={alive}) == 1 and store.get_run(orphan)["status"] == "interrupted"


def test_newest_exchange_survives_a_large_system_message():
    from horizon.runtime import _bound_protocol_messages
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}} for i in range(4)]
    messages = [{"role": "system", "content": "s" * 6000}, {"role": "user", "content": "u" * 3000},
                {"role": "assistant", "content": "", "tool_calls": calls},
                *[{"role": "tool", "tool_call_id": f"c{i}", "content": f"R{i} " + "r" * 3000} for i in range(4)]]
    bounded = _bound_protocol_messages(messages, 8000)
    assert [item["role"] for item in bounded][-5:] == ["assistant", "tool", "tool", "tool", "tool"]
    assert len(json.dumps(bounded)) <= 8000


def test_exchange_and_user_turn_share_the_budget():
    from horizon.runtime import _bound_protocol_messages
    def exchange(count, size):
        calls = [{"id": f"c{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                 for i in range(count)]
        return [{"role": "assistant", "content": "", "tool_calls": calls},
                *[{"role": "tool", "tool_call_id": f"c{i}", "content": "r" * size} for i in range(count)]]
    request = "x" * 3000 + " Keep the public API unchanged."
    bounded = _bound_protocol_messages([{"role": "system", "content": "s"}, {"role": "user", "content": request},
                                        *exchange(4, 1500)], 8000)
    assert bounded[1]["content"].endswith("Keep the public API unchanged.") and bounded[-1]["role"] == "tool"
    many = _bound_protocol_messages([{"role": "system", "content": "s" * 6000}, {"role": "user", "content": "u"},
                                     *exchange(13, 2000)], 8000)
    tools = [item for item in many if item["role"] == "tool"]
    assert len(tools) == 13 and all(item["content"] for item in tools)
    # Too many results for the room left: the user's short request is kept whole rather than squeezed.
    short = "y" * 1000 + " Keep the public API unchanged."
    crowded = _bound_protocol_messages([{"role": "system", "content": "s" * 9000}, {"role": "user", "content": short},
                                        *exchange(13, 2000)], 8000)
    assert any(item["role"] == "user" and item["content"] == short for item in crowded)
    assert len(json.dumps(crowded)) <= 8000
    # A long request that must be clipped keeps its ending.
    long = _bound_protocol_messages([{"role": "system", "content": "s"},
                                     {"role": "user", "content": "z" * 20000 + " Keep the public API unchanged."}], 8000)
    assert long[1]["content"].endswith("Keep the public API unchanged.") and "[...]" in long[1]["content"]


def test_context_tokens_alone_raise_the_character_budget():
    from horizon.profiles import resolve_profile

    runtime = object.__new__(Runtime)
    runtime._chars_per_token = {"r": 3.0}
    # The Codex coding profile asks for 64k tokens and sets no character cap.
    defaults = resolve_profile("codex", "gpt-5").budgets_for("coding")
    assert defaults["context_tokens"] == 64000 and "context_chars" not in defaults
    config = {"budgets": budgets_for("coding", defaults)}
    assert runtime._context_budget("r", config) == 192_000
    # An explicit context_chars wins over the token window.
    capped = {"budgets": budgets_for("coding", {**defaults, "context_chars": 10_000})}
    assert runtime._context_budget("r", capped) == 10_000
    # Neither given keeps the default.
    assert runtime._context_budget("r", {"budgets": budgets_for("chat", {})}) == 24000
