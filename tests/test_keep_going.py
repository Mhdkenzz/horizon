"""Runs that go on through failures: retries, growing budgets, a new approach, and automatic resume."""
import asyncio
import json
import time
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from horizon import runtime_recovery
from horizon.codex import _rpc_error
from horizon.ledger import Ledger
from horizon.profiles import resolve_profile
from horizon.providers import Provider, ProviderAllowance, ProviderError, ProviderUnavailable
from horizon.runtime import Runtime
from horizon.runtime_recovery import RunRecovery
from horizon.store import Store
from horizon.tools import Toolbox

from test_ade import PATCH, ScriptedProvider, application, finish, start, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)
from test_autonomy import with_tests
from test_handoff import Models, begin, is_coding, talk
from test_stop_nudge import ADD, run_task

OUTAGE = "Could not connect to provider"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(runtime_recovery, "RETRY_WAITS", (0, 0, 0, 0, 0))
    monkeypatch.setattr(runtime_recovery, "CHAT_RETRY_WAITS", (0, 0))


def fail(error):
    raise error


def chat(tmp_path, respond, *, auto_resume=None, **options):
    """Run one chat request to its end, straight on the runtime."""
    async def go():
        store = Store(tmp_path / "chat.sqlite")
        provider = respond if isinstance(respond, ScriptedProvider) else ScriptedProvider(respond)
        runtime = Runtime(store, Toolbox(tmp_path / "files"), provider)
        runtime.auto_resume = auto_resume
        run = runtime.start(store.create_conversation()["id"], "Look into it", **options)
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        await runtime.close()
        return store, provider, store.get_run(run["id"])
    return asyncio.run(go())


def kinds(store, run_id, kind):
    return [event["data"] for event in store.events(run_id, kind=kind)]


# Retries

def test_a_dropped_connection_is_retried_and_the_run_completes(tmp_path):
    store, provider, run = chat(tmp_path, lambda turn, *_: fail(ProviderUnavailable(OUTAGE)) if turn < 3 else text("Hi"))
    assert run["status"] == "completed" and len(provider.requests) == 3
    assert [item["attempt"] for item in kinds(store, run["id"], "model_retry")] == [1, 2]
    assert [step["status"] for step in Ledger(store).steps(run["id"])] == ["failed", "failed", "succeeded"]


def test_a_retry_does_not_use_up_model_turns(tmp_path):
    _, _, run = chat(tmp_path, lambda turn, *_: fail(ProviderUnavailable(OUTAGE)) if turn == 1 else
                     use("list_files") if turn == 2 else text("Hi"), config={"budgets": {"model_turns": 2}})
    assert run["status"] == "completed"


@pytest.mark.parametrize("error, requests", [
    (ProviderUnavailable(OUTAGE), 3),  # A chat waits less than a coding run.
    (ProviderUnavailable("Provider request timed out", retries=1), 2),
    (ProviderError("Provider returned HTTP 401"), 1),
    (ProviderAllowance("Codex usage limit reached."), 1),
    (RuntimeError("bug"), 1)])
def test_retries_are_bounded_and_only_for_temporary_failures(tmp_path, error, requests):
    _, provider, run = chat(tmp_path, lambda *_: fail(error))
    assert run["status"] == "failed" and run["error"] == str(error) and len(provider.requests) == requests


def test_no_retry_that_would_outlast_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_recovery, "CHAT_RETRY_WAITS", (2, 8))
    _, provider, run = chat(tmp_path, lambda *_: fail(ProviderUnavailable(OUTAGE)), config={"budgets": {"seconds": 15}})
    assert run["status"] == "failed" and len(provider.requests) == 1


@pytest.mark.parametrize("status, temporary", [(503, True), (429, True), (408, True), (400, False), (401, False)])
def test_http_failures_are_sorted_into_temporary_and_lasting(status, temporary):
    provider = Provider("openai", model="m", env={"OPENAI_API_KEY": "k"},
                        transport=httpx.MockTransport(lambda request: httpx.Response(status)))
    with pytest.raises(ProviderError, match=str(status)) as caught:
        asyncio.run(provider.complete([{"role": "user", "content": "hi"}]))
    assert isinstance(caught.value, ProviderUnavailable) is temporary


def test_codex_failures_are_sorted_too():
    assert isinstance(_rpc_error({"message": "You hit your usage limit"}), ProviderAllowance)
    assert isinstance(_rpc_error({"message": "stream disconnected"}), ProviderUnavailable)
    assert type(_rpc_error({"message": "unauthorized"})) is ProviderError


# Growing budgets

def reader(tmp_path, count):
    (tmp_path / "files").mkdir(exist_ok=True)
    for index in range(count):
        (tmp_path / "files" / f"{index}.txt").write_text(str(index))


def test_growth_stops_after_its_rounds(tmp_path):
    reader(tmp_path, 200)
    store, provider, run = chat(tmp_path, lambda turn, _, tools: use("read_file", path=f"{turn}.txt") if tools else text("Partly."))
    grown = [item for item in kinds(store, run["id"], "budget_extended") if item["budget"] == "tool_calls"]
    calls = [step for step in Ledger(store).steps(run["id"]) if step["kind"] == "tool"]
    base = grown[0]["added"]
    assert [item["extensions_left"] for item in grown] == [1, 0] and len(calls) == 3 * base
    assert kinds(store, run["id"], "tool_budget_exhausted") == [{"agent": None, "limit": 3 * base}]


def test_a_run_that_repeats_itself_gets_no_more(tmp_path):
    reader(tmp_path, 2)
    store, _, run = chat(tmp_path, lambda turn, _, tools: use("read_file", path="1.txt") if tools else text("Partly."))
    assert not kinds(store, run["id"], "budget_extended") and kinds(store, run["id"], "tool_budget_exhausted")


def test_a_limit_the_user_chose_is_kept_also_after_a_resume(tmp_path):
    reader(tmp_path, 20)
    store, _, run = chat(tmp_path, lambda turn, _, tools: use("read_file", path=f"{turn}.txt") if tools else text("Partly."),
                         config={"budgets": {"tool_calls": 3}})
    assert not kinds(store, run["id"], "budget_extended")
    config = Ledger(store).inputs(run["id"])["config"]
    assert config["fixed_budgets"] == ["tool_calls"]
    # A resumed run passes every value along, so it is told which of them were chosen.
    assert RunRecovery(config, 2).left == {"tool_calls": 0, "model_turns": 2, "seconds": 2}


def test_time_and_turns_grow_with_progress(tmp_path, monkeypatch):
    reader(tmp_path, 10)
    seen = []

    async def go():
        store = Store(tmp_path / "chat.sqlite")
        runtime = Runtime(store, Toolbox(tmp_path / "files"), ScriptedProvider(respond))
        original = runtime._run_recovery

        def small(*args):
            state = original(*args)
            args[1]["budgets"].update(model_turns=3)
            args[1]["run_budget_caps"].update(model_turns=3)
            state.base.update(model_turns=3)
            state.base["seconds"] = 10 ** 6  # Always in its last half, so time is asked for at once.
            return state
        monkeypatch.setattr(runtime, "_run_recovery", small)
        run = runtime.start(store.create_conversation()["id"], "Read")
        await runtime.tasks[run["id"]]
        return store, store.get_run(run["id"])

    def respond(turn, *_):
        seen.append(turn)
        return use("read_file", path=f"{turn}.txt") if turn < 5 else text("Done.")
    store, run = asyncio.run(go())
    assert run["status"] == "completed" and len(seen) == 5
    grown = [item["budget"] for item in kinds(store, run["id"], "budget_extended")]
    assert grown.count("model_turns") == 1 and grown.count("seconds") == 1


def test_the_profile_sets_how_often_budgets_grow():
    assert resolve_profile("codex", "gpt-6-luna").extensions == 2
    assert resolve_profile("ollama", "qwen3:4b-instruct").extensions == 1


# A new approach

def failed_check(output="FAILED test_a: 1 != 2 in 0.12s"):
    return {"returncode": 1, "stdout": output}


def recovery():
    return RunRecovery({"budgets": {"tool_calls": 4, "model_turns": 4, "seconds": 60}, "fixed_budgets": []}, 2)


def test_the_same_failure_after_different_edits_suggests_another_approach():
    state = recovery()
    results = []
    for attempt in range(6):
        state.note("replace_text", {"path": "a.py"})
        results.append(state.note("run_verification", failed_check(f"FAILED test_a: 1 != 2 in 0.{attempt}s")))
    assert ["advice" in result for result in results] == [False, False, True, True, True, True]
    assert "3 times" in results[2]["advice"] and state.stuck
    state.note("run_verification", {"returncode": 0})
    assert not state.stuck


def test_a_changed_failure_or_an_unedited_rerun_is_not_being_stuck():
    state = recovery()
    for attempt in range(8):
        state.note("replace_text", {"path": "a.py"})
        assert "advice" not in state.note("run_verification", failed_check(f"{8 - attempt} failed"))
    for _ in range(8):
        assert "advice" not in state.note("run_verification", failed_check("1 failed"))


def test_a_row_of_failed_calls_is_pointed_out_and_ends_growth():
    state = recovery()
    results = [state.note("read_file", {"error": "No such file"}) for _ in range(12)]
    assert [index for index, result in enumerate(results, 1) if "advice" in result] == [4, 8, 12] and state.stuck
    state.note("read_file", {"content": "x"})
    assert not state.stuck


def test_work_after_a_nudge_earns_a_new_check_and_new_nudges(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, *_):
        if turn in (1, 2):
            return text("All done.")
        if turn == 3:
            return use("replace_text", path="calc.py", before="def add(a, b):", after="def add(a, b):  # adds")
        if turn == 4:
            return text("Now it is done.")  # Used to end the run: both nudges were spent.
        if turn == 5:
            return use("replace_text", path="calc.py", before="a - b", after="a + b")
        return text("Fixed.")
    provider, detail = run_task(tmp_path, repo, respond)
    assert detail["run"]["status"] == "completed", detail["run"]


def test_endless_edits_that_never_pass_still_end(tmp_path, repo, bubblewrap):  # noqa: F811
    provider, detail = run_task(tmp_path, repo, lambda turn, *_: text("All done.") if turn % 2 else
                                use("replace_text", path="calc.py", before="    return", after="    # More\n    return"))
    assert detail["run"]["status"] == "incomplete" and len(provider.requests) < 14


# Automatic resume

def serve(tmp_path, provider):
    return TestClient(application(tmp_path, provider), base_url="http://127.0.0.1")


def wait_for(check, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if found := check():
            return found
        time.sleep(0.02)
    raise AssertionError("It did not happen in time")


class Slow(ScriptedProvider):
    """Holds its first answer until the server is gone."""

    async def complete(self, messages, tools=None):
        self.requests.append(messages)
        if len(self.requests) == 1:
            await asyncio.sleep(60)
        return self.respond(len(self.requests), messages, tools)


def test_a_run_stopped_by_a_restart_goes_on_by_itself(tmp_path, repo, bubblewrap, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    provider = Slow(lambda turn, *_: use("apply_patch", patch=PATCH) if turn == 2 else text("Fixed."))
    with serve(tmp_path, provider) as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        first = start(client, mode="coding", task_id=task["id"], verification=ADD)
        wait_for(lambda: provider.requests)
    store = Store(tmp_path / "horizon.sqlite")
    assert store.get_run(first)["status"] == "interrupted"
    with serve(tmp_path, provider) as client:
        conversation = store.get_run(first)["conversation_id"]
        second = wait_for(lambda: [run for run in store.runs(conversation) if run["id"] != first])[0]["id"]
        detail = finish(client, second)
    assert detail["run"]["status"] == "completed", detail["run"]
    assert detail["inputs"]["parent_id"] == first
    assert kinds(store, second, "auto_resumed") == [{"from": first, "reason": "Horizon stopped while this run was active",
                                                     "attempt": 1}]
    assert "stopped before it was done" in json.dumps(provider.requests[1])


def test_a_cancelled_run_is_never_resumed(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    provider = Slow(lambda *_: text("Hi"))
    with serve(tmp_path, provider) as client:
        run = start(client)
        wait_for(lambda: provider.requests)
        assert client.post(f"/api/runs/{run}/cancel").json()["cancelled"] is True
        assert finish(client, run)["run"]["status"] == "cancelled"
    with serve(tmp_path, provider):
        time.sleep(0.3)
    assert len(provider.requests) == 1


def stopped(tmp_path, config=None, chain=0):
    """A run the server left behind, after ``chain`` automatic resumes."""
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation, parent = store.create_conversation()["id"], None
    for index in range(chain + 1):
        run = ledger.start(conversation, "ollama", "test-model", "chat", "Do it", config or {}, parent_id=parent)["id"]
        if index:
            store.add_event(run, "auto_resumed", {})
        ledger.finish(run, "interrupted", error="Process restarted")
        parent = run
    runtime = Runtime(store, Toolbox(tmp_path / "files"), ScriptedProvider(lambda *_: text("Done.")))
    return store, ledger, runtime, conversation, parent


def resume_all(runtime):
    async def go():
        await runtime.resume_due()
        await asyncio.gather(*runtime.tasks.values())
    runtime.auto_resume = runtime.resume
    asyncio.run(go())


def test_resumes_in_a_row_are_limited(tmp_path):
    store, ledger, runtime, conversation, last = stopped(tmp_path, chain=3)
    resume_all(runtime)
    assert len(store.runs(conversation)) == 4 and not ledger.due_resumes()
    assert "3 times in a row" in kinds(store, last, "auto_resume_skipped")[0]["reason"]


def test_a_goals_own_runs_are_left_to_the_goal(tmp_path):
    store, ledger, runtime, conversation, _ = stopped(tmp_path, config={"goal_id": "g"})
    resume_all(runtime)
    assert len(store.runs(conversation)) == 1 and not ledger.due_resumes()


def test_a_newer_message_wins_over_a_planned_resume(tmp_path):
    store, ledger, runtime, conversation, old = stopped(tmp_path)
    newer = ledger.start(conversation, "ollama", "test-model", "chat", "Something else", {})["id"]
    ledger.finish(newer, "completed")
    resume_all(runtime)
    assert len(store.runs(conversation)) == 2 and kinds(store, old, "auto_resume_skipped")


def test_an_action_with_an_unknown_outcome_still_waits_for_a_person(tmp_path):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "test-model", "chat", "Do it", {})["id"]
    ledger.begin_step(run, "tool", "run_command", None, {}, mutates=True)
    ledger.finish(run, "interrupted")
    resume_all(Runtime(store, Toolbox(tmp_path / "files"), ScriptedProvider(lambda *_: text())))
    assert len(store.runs(conversation)) == 1
    assert "unknown outcome" in kinds(store, run, "auto_resume_skipped")[0]["reason"]


def test_an_old_or_cancelled_plan_is_dropped(tmp_path):
    store, ledger, runtime, conversation, run = stopped(tmp_path)
    assert ledger.stop(run) == "unplanned" and ledger.stop(run) is None
    store._transaction(lambda conn: conn.execute("INSERT INTO run_resumes VALUES (?,?,?)", (run, time.time() - 90_000, "x")))
    reported = []
    runtime._report_back = lambda *args: reported.append(args)
    resume_all(runtime)
    assert len(store.runs(conversation)) == 1 and not ledger.due_resumes()
    assert reported == [(run, "interrupted", "Process restarted")]  # The chat that waits for this work hears about it.


def test_a_stop_in_the_last_moment_wins_over_the_resume(tmp_path):
    store, ledger, runtime, conversation, run = stopped(tmp_path)
    reported = []
    runtime._report_back = lambda *args: reported.append(args)

    def late(run_id):
        assert ledger.stop(run_id) == "unplanned"
        return runtime.resume(run_id, planned=True)
    runtime.auto_resume = late
    asyncio.run(runtime.resume_due())
    assert len(store.runs(conversation)) == 1 and not reported


def test_a_run_resumed_by_hand_is_not_resumed_again(tmp_path):
    store, ledger, runtime, conversation, run = stopped(tmp_path)
    child = ledger.start(conversation, "ollama", "test-model", "chat", "Do it", {}, parent_id=run)["id"]
    assert ledger.stop(run) is None and ledger.stop(child) == "requested"


def test_a_stop_that_an_outage_overtakes_still_counts(tmp_path):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    for how in ("failed", "interrupted"):
        run = ledger.start(store.create_conversation()["id"], "ollama", "m", "chat", "Do it", {})["id"]
        ledger.stop(run)
        assert ledger.finish(run, how, error="Outage", resume_at=time.time() if how == "failed" else None) == "cancelled"
        assert store.get_run(run)["status"] == "cancelled" and not ledger.resume_planned(run)


def test_a_run_can_be_cancelled_from_another_thread(tmp_path):
    async def forever(*_, **__):
        await asyncio.sleep(60)
    store = Store(tmp_path / "ledger.sqlite")
    provider = ScriptedProvider(lambda *_: text())
    provider.complete = forever
    runtime, conversation = Runtime(store, Toolbox(tmp_path / "files"), provider), store.create_conversation()["id"]

    async def go():
        asyncio.get_running_loop().set_debug(True)  # Then a task cancelled from the wrong thread raises.
        run = runtime.start(conversation, "Wait")["id"]
        task = runtime.tasks[run]
        await asyncio.sleep(0.1)
        assert await asyncio.to_thread(runtime.cancel, run)
        await asyncio.wait({task}, timeout=5)
        return store.get_run(run)["status"]
    assert asyncio.run(go()) == "cancelled"


def worked_then(error):
    return lambda turn, *_: use("list_files") if turn == 1 else fail(error)


def test_an_outage_that_outlasts_the_retries_is_resumed_later(tmp_path):
    store, _, run = chat(tmp_path, worked_then(ProviderUnavailable(OUTAGE)), auto_resume=lambda run_id: None)
    assert run["status"] == "failed" and run["error"].endswith("continue this by itself in about 5 minutes.")
    [(planned,)] = store._transaction(lambda conn: [tuple(row) for row in conn.execute("SELECT resume_at FROM run_resumes")])
    assert 200 < planned - time.time() <= 300


def test_a_usage_limit_is_resumed_after_it_resets(tmp_path):
    provider = ScriptedProvider(worked_then(ProviderAllowance("Codex usage limit reached.")))

    async def resets():
        return time.time() + 7200
    provider.allowance_resets_at = resets
    _, _, run = chat(tmp_path, provider, auto_resume=lambda run_id: None)
    assert "in about 2 hours" in run["error"]


@pytest.mark.parametrize("respond, resume", [
    (lambda *_: fail(ProviderUnavailable(OUTAGE)), True),  # Nothing was done yet.
    (worked_then(ProviderError("Provider returned HTTP 401")), True),
    (worked_then(ProviderUnavailable(OUTAGE)), False)])  # No server is there to continue it.
def test_no_resume_is_promised_when_none_will_come(tmp_path, respond, resume):
    store, _, run = chat(tmp_path, respond, auto_resume=(lambda run_id: None) if resume else None)
    assert run["status"] == "failed" and "by itself" not in run["error"]
    assert not store._transaction(lambda conn: conn.execute("SELECT 1 FROM run_resumes").fetchall())


def test_code_work_a_chat_started_reports_once_after_a_restart(tmp_path, repo, bubblewrap, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    monkeypatch.setenv("HORIZON_GOALS", "0")
    with_tests(repo)
    release = []

    class Held(ScriptedProvider):
        async def complete(self, messages, tools=None):
            while is_coding(tools) and not release:
                await asyncio.sleep(0.02)
            return await super().complete(messages, tools)
    provider = Held(Models(begin()))
    with serve(tmp_path, provider) as client:
        thread, _ = talk(client, repo)
        store = Store(tmp_path / "horizon.sqlite")
        coding, = store._transaction(lambda conn: [row["id"] for row in conn.execute(
            "SELECT id FROM runs WHERE mode='coding'")])
        wait_for(lambda: any(step["kind"] == "model" for step in Ledger(store).steps(coding)))
    assert store.get_run(coding)["status"] == "interrupted" and len(replies(store, thread)) == 1
    release.append(True)
    with serve(tmp_path, provider):
        assert "is done and its checks passed" in wait_for(lambda: replies(store, thread)[1:], 20)[0]
    assert len(replies(store, thread)) == 2


def replies(store, thread):
    return [item["content"] for item in store.messages(thread) if item["role"] == "assistant"]


def test_code_work_that_cannot_resume_is_reported_then(tmp_path):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    chat_thread, work = store.create_conversation()["id"], store.create_conversation()["id"]
    run = ledger.start(work, "ollama", "test-model", "chat", "Do it", {"origin_conversation": chat_thread})["id"]
    ledger.begin_step(run, "tool", "run_command", None, {}, mutates=True)
    ledger.finish(run, "interrupted", error="Process restarted")
    resume_all(Runtime(store, Toolbox(tmp_path / "files"), ScriptedProvider(lambda *_: text())))
    assert "is not finished" in replies(store, chat_thread)[0]


def test_stopping_code_work_before_its_resume_is_reported(tmp_path):
    with serve(tmp_path, ScriptedProvider(lambda *_: text())) as client:
        store, ledger = client.app.state.store, client.app.state.ledger
        chat_thread, work = store.create_conversation()["id"], store.create_conversation()["id"]
        run = ledger.start(work, "ollama", "test-model", "chat", "Do it", {"origin_conversation": chat_thread})["id"]
        ledger.finish(run, "failed", error="Outage", resume_at=time.time() + 600)
        assert client.post(f"/api/runs/{run}/cancel").json()["cancelled"]
        assert "was stopped" in replies(store, chat_thread)[0]
