import asyncio
import copy
import json
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from horizon.coding import CodingTools
from horizon.profiles import resolve_profile
from horizon.run_policy import RunPolicy
from horizon.runtime import Runtime
from horizon.runtime_loop import _check_groups
from horizon.runtime_verification import TaskVerification
from horizon.store import Store
from horizon.tools import Toolbox

from test_ade import PATCH, ScriptedProvider, application, finish, start, text, use
from test_ade import bubblewrap  # noqa: F401,F811  (fixture)

ADD = ["python3", "-c", "import calc; assert calc.add(2, 3) == 5"]


def nudges(provider):
    return [item["content"] for item in provider.requests[-1]
            if item.get("role") == "user" and "not verified yet" in item["content"]]


def run_task(tmp_path, repo, respond, nudge_limit=None):
    provider = ScriptedProvider(respond)
    if nudge_limit is not None:
        provider.profile = replace(resolve_profile("openai", "x"), stop_nudges=nudge_limit)
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        run = start(client, mode="coding", task_id=task["id"], verification=ADD)
        return provider, finish(client, run)


def criterion_of(messages):
    system = "\n".join(item["content"] for item in messages if item.get("role") in {"system", "developer"})
    return json.JSONDecoder().raw_decode(system.split("Horizon saved checklist: ", 1)[1])[0][0]["id"]


def last_tool(messages):
    return next(json.loads(item["content"]) for item in reversed(messages) if item.get("role") == "tool")


def test_nudge_after_early_stop_lets_the_model_finish(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        criterion = criterion_of(messages)
        if turn == 1:
            return text("All done.")  # Stops with the bug still in place and nothing verified.
        if turn == 2:
            return use("apply_patch", patch=PATCH)
        if turn == 3:
            return use("run_verification", criteria=[criterion])
        if turn == 4:
            return use("check_criterion", criterion_id=criterion, step_id=last_tool(messages)["step_id"], note="ok")
        return text("Fixed.")

    provider, detail = run_task(tmp_path, repo, respond)
    assert detail["run"]["status"] == "completed", detail
    assert detail["criteria"][0]["status"] == "verified"
    [nudge] = nudges(provider)
    assert "Task is done" in nudge and "failed" in nudge  # The harness check ran and failed honestly.


def test_exhausted_nudges_leave_the_run_incomplete(tmp_path, repo, bubblewrap):  # noqa: F811
    provider, detail = run_task(tmp_path, repo, lambda *_: text("All done."))
    assert detail["run"]["status"] == "incomplete"
    assert "lack successful verification" in detail["run"]["error"]
    assert len(provider.requests) == 3 and len(nudges(provider)) == 2  # The default allows two nudges.
    assert detail["criteria"][0]["status"] == "pending"

    (tmp_path / "none").mkdir()
    provider, detail = run_task(tmp_path / "none", repo, lambda *_: text("All done."), nudge_limit=0)
    assert detail["run"]["status"] == "incomplete" and len(provider.requests) == 1 and not nudges(provider)


def test_harness_runs_the_check_on_stop_and_verifies_criteria(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        if turn == 1:
            return use("apply_patch", patch=PATCH)
        return text("Fixed it.")  # Stops without verifying; the harness runs the check itself.

    provider, detail = run_task(tmp_path, repo, respond)
    assert detail["run"]["status"] == "completed", detail
    [criterion] = detail["criteria"]
    assert criterion["status"] == "verified" and criterion["evidence"]
    evidence = next(step for step in detail["steps"] if step["id"] == criterion["evidence"])
    assert evidence["name"] == "run_verification" and evidence["status"] == "succeeded"
    assert evidence["input"]["command"] == ADD
    assert len(provider.requests) == 2 and not nudges(provider)


def test_no_nudge_or_harness_check_when_nothing_is_unverified(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        criterion = criterion_of(messages)
        if turn == 1:
            return use("apply_patch", patch=PATCH)
        if turn == 2:
            return use("run_verification", criteria=[criterion])
        if turn == 3:
            return use("check_criterion", criterion_id=criterion, step_id=last_tool(messages)["step_id"], note="ok")
        return text("Verified.")

    provider, detail = run_task(tmp_path, repo, respond)
    assert detail["run"]["status"] == "completed" and len(provider.requests) == 4
    assert not nudges(provider)
    assert sum(step["name"] == "run_verification" for step in detail["steps"]) == 1


def test_chat_run_without_criteria_is_not_nudged(tmp_path):
    provider = ScriptedProvider(lambda *_: text("Hello."))
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = client.post(f"/api/conversations/{thread}/runs", json={"content": "Hi"}).json()["run"]["id"]
        detail = finish(client, run)
    assert detail["run"]["status"] == "completed" and not nudges(provider)


def run_with_events(tmp_path, repo, respond, **payload):
    provider = ScriptedProvider(respond)
    return run_provider_with_events(tmp_path, repo, provider, **payload)


def run_provider_with_events(tmp_path, repo, provider, **payload):
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        run = start(client, mode="coding", task_id=task["id"], verification=ADD, **payload)
        detail = finish(client, run)
        return detail, client.app.state.store.events(run)


@pytest.mark.parametrize("path", ["stop", "tool-budget", "model-budget"])
def test_small_model_shared_pass_does_not_auto_verify_multiple_requirements(tmp_path, repo, bubblewrap, path):
    def respond(turn, *_):
        if turn == 1:
            return use("replace_text", path="calc.py", before="a - b", after="a + b")
        return text("All done.")

    provider = ScriptedProvider(respond)
    provider.profile = resolve_profile("ollama", "local:4b")
    budgets = {"tool-budget": {"tool_calls": 1}, "model-budget": {"model_turns": 2}}.get(path, {})
    detail, events = run_provider_with_events(tmp_path, repo, provider, budgets=budgets,
                                              criteria=["Addition works", "Subtraction works"])
    assert detail["run"]["status"] == "incomplete" and "shared check" in detail["run"]["error"]
    assert all(item["status"] == "pending" for item in detail["criteria"])
    [receipt] = [s for s in detail["steps"] if s["name"] == "run_verification"]
    assert receipt["status"] == "succeeded" and receipt["input"]["harness"]
    assert sum(e["kind"] == "stop_nudge" for e in events) == (2 if path == "stop" else 0)
    assert len(provider.requests) == (4 if path == "stop" else 2)


def test_small_model_confirming_one_requirement_does_not_sign_off_the_other(tmp_path, repo, bubblewrap):
    def respond(turn, messages, _):
        if turn == 1:
            return use("replace_text", path="calc.py", before="a - b", after="a + b")
        if turn == 2:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == 3:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=last_tool(messages)["step_id"],
                       note="add() adds.")
        return text("All done.")

    provider = ScriptedProvider(respond)
    provider.profile = resolve_profile("ollama", "local:4b")
    detail, _ = run_provider_with_events(tmp_path, repo, provider, criteria=["Addition works", "Subtraction works"])
    assert [item["status"] for item in detail["criteria"]] == ["verified", "pending"]
    assert detail["run"]["status"] == "incomplete" and "shared check" in detail["run"]["error"]


def test_small_model_saying_incomplete_stands_when_the_check_passes(tmp_path, repo, bubblewrap):
    provider = ScriptedProvider(lambda turn, *_: use("replace_text", path="calc.py", before="a - b", after="a + b")
                                if turn == 1 else text("Incomplete: rounding is missing."))
    provider.profile = resolve_profile("ollama", "local:4b")
    detail, _ = run_provider_with_events(tmp_path, repo, provider, criteria=["Addition works"])
    assert detail["run"]["status"] == "incomplete" and "rounding is missing" in detail["run"]["error"]
    assert len(provider.requests) == 2


def test_small_model_can_use_the_shared_receipt_without_rerunning_the_check(tmp_path, repo, bubblewrap):
    def respond(turn, messages, _):
        if turn == 1:
            return use("replace_text", path="calc.py", before="a - b", after="a + b")
        if turn in (3, 4):
            [nudge] = [m["content"] for m in messages if "the step_id for check_criterion is" in m.get("content", "")]
            assert "full request" in nudge and "what the check actually exercises" in nudge
            step = nudge.split("the step_id for check_criterion is ", 1)[1].split(",", 1)[0]
            checklist = next(m["content"].split("Horizon saved checklist: ", 1)[1] for m in messages
                             if m["role"] in {"system", "developer"} and "Horizon saved checklist: " in m["content"])
            items, _ = json.JSONDecoder().raw_decode(checklist)
            notes = ["The approved check asserts add(2, 3) == 5.", "calc.py still defines add(a, b)."]
            return use("check_criterion", criterion_id=items[turn - 3]["id"], step_id=step, note=notes[turn - 3])
        return text("Fixed addition without changing its signature.")

    provider = ScriptedProvider(respond)
    provider.profile = resolve_profile("lmstudio", "local-4b")
    detail, events = run_provider_with_events(tmp_path, repo, provider,
                                              criteria=["Addition works", "Keep the signature"])
    assert detail["run"]["status"] == "completed" and len(provider.requests) == 5, detail["run"]
    [receipt] = [s for s in detail["steps"] if s["name"] == "run_verification"]
    assert {item["evidence"] for item in detail["criteria"]} == {receipt["id"]}
    assert not any(e["kind"] == "completion_review" for e in events)


@pytest.mark.parametrize("own_check", [False, True], ids=["single-fallback", "own-checks"])
def test_small_model_does_not_need_confirmation_for_a_single_fallback_or_own_checks(
        tmp_path, repo, bubblewrap, own_check):
    edit = use("replace_text", path="calc.py", before="a - b", after="a + b")
    provider = ScriptedProvider(lambda turn, *_: edit if turn == 1 else text("Fixed."))
    provider.profile = resolve_profile("ollama", "local:4b")
    criteria = ([{"description": name, "check": ADD} for name in ("Addition works", "The check passes")]
                if own_check else ["Addition works"])
    detail, _ = run_provider_with_events(tmp_path, repo, provider, criteria=criteria)
    assert detail["run"]["status"] == "completed" and len(provider.requests) == 2


def test_harness_check_emits_a_matching_tool_result(tmp_path, repo, bubblewrap):  # noqa: F811
    detail, events = run_with_events(
        tmp_path, repo, lambda turn, *_: use("apply_patch", patch=PATCH) if turn == 1 else text("Fixed it."))
    [started] = [e["data"] for e in events if e["kind"] == "tool_started"
                 and e["data"]["tool"] == "run_verification"]
    [result] = [e["data"] for e in events if e["kind"] == "tool_result"
                and e["data"]["activity_id"] == started["activity_id"]]
    assert result["status"] == "done" and result["step_id"] and result["tool"] == "run_verification"
    assert result["tool_call_id"] == started["tool_call_id"]


def test_model_cannot_mark_its_own_calls_as_harness_calls(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        if turn == 1:
            return use("apply_patch", patch=PATCH, harness=True)
        if turn == 2:
            return use("run_verification", criteria=[criterion_of(messages)], harness=True)
        return text("done")

    detail, _ = run_with_events(tmp_path, repo, respond)
    steps = [s for s in detail["steps"] if s["kind"] == "tool"]
    patch = next(s for s in steps if s["name"] == "apply_patch")
    first_check = next(s for s in steps if s["name"] == "run_verification")  # The model's own, before it stopped.
    assert not (patch.get("input") or {}).get("harness") and not (first_check.get("input") or {}).get("harness")
    assert [s for s in steps if (s.get("input") or {}).get("harness")] == steps[-1:]  # Only the harness's own.


def test_harness_check_does_not_use_the_model_tool_budget(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        if turn == 1:
            return text("All done.")  # Bug still present: the harness check fails and the model is nudged.
        if turn == 2:
            return use("apply_patch", patch=PATCH)
        return use("run_verification", criteria=[criterion_of(messages)])

    detail, _ = run_with_events(tmp_path, repo, respond, budgets={"tool_calls": 2})
    own = [s for s in detail["steps"] if s["name"] == "run_verification" and not (s.get("input") or {}).get("harness")]
    assert [s["status"] for s in own] == ["succeeded"]


class FakeLedger:
    """Records which criteria the harness tries to mark verified. ``reject`` refuses a check: a reason for every
    criterion, or a dict of reasons by criterion id. ``stale`` lists criteria whose saved status went stale."""

    def __init__(self, reject=None, ids=("c1",), stale=()):
        self.checked, self.reject, self.ids, self.stale = [], reject, ids, set(stale)
        self.verified = set()

    def criterion_command(self, run_id, criterion):
        return ADD

    def baseline(self, run_id):
        return None

    def check(self, run_id, criterion_id, step_id, note):
        self.checked.append(criterion_id)
        reason = self.reject.get(criterion_id) if isinstance(self.reject, dict) else self.reject
        if reason:
            return {"error": reason}
        self.verified.add(criterion_id)
        return {"verified": criterion_id, "evidence": step_id}

    def criteria(self, run_id):
        return [{"id": item, "status": "verified" if item in self.verified and item not in self.stale
                 else "stale" if item in self.stale else "pending"} for item in self.ids]


class StubStop(TaskVerification):
    """Only the parts of the runtime that the stop-time check touches; ``result`` is the fake grader's answer."""

    def __init__(self, ledger, result):
        self.ledger, self.result = ledger, result

    def _event(self, *args, **kwargs):
        pass

    def _tool_result_event(self, *args, **kwargs):
        pass

    async def _tool(self, *args, **kwargs):
        return copy.deepcopy(self.result)


PENDING = [{"id": "c1", "description": "Add works", "check": None, "status": "pending"}]
UNUSABLE_GRADER_RESULTS = [
    pytest.param(None, id="no-result"),
    pytest.param("ok", id="text"),
    pytest.param({}, id="empty-dict"),
    pytest.param({"command_completed": True, "returncode": 1, "step_id": "s1", "stderr": "boom"}, id="failed"),
    pytest.param({"command_completed": True, "returncode": 0, "step_id": "s1", "timed_out": True}, id="timeout"),
    pytest.param({"command_completed": True, "returncode": False, "step_id": "s1"}, id="bool-as-returncode"),
    pytest.param({"command_completed": "yes", "returncode": "0", "step_id": "s1"}, id="string-fields"),
    pytest.param({"command_completed": True, "returncode": 0}, id="no-receipt"),
    pytest.param({"error": "Verification infrastructure unavailable"}, id="infrastructure-error"),
    pytest.param({"command_completed": True, "returncode": 0, "step_id": "s1", "timed_out": []}, id="empty-list-timeout"),
    pytest.param({"command_completed": True, "returncode": 0, "step_id": "s1", "error": []}, id="empty-list-error"),
    pytest.param({"command_completed": True, "returncode": 0, "step_id": "s1", "timed_out": 0}, id="zero-timeout"),
]


@pytest.mark.parametrize("result", UNUSABLE_GRADER_RESULTS)
async def test_stop_check_with_failed_or_unusable_grader_result_verifies_nothing(result):
    ledger = FakeLedger()
    note = await StubStop(ledger, result)._verify_on_stop("run", "conv", None, None, PENDING, {})
    assert ledger.checked == [] and "failed" in note


async def test_stop_check_clean_pass_verifies_the_criteria():
    ledger = FakeLedger()
    result = {"command_completed": True, "returncode": 0, "step_id": "s1"}
    note = await StubStop(ledger, result)._verify_on_stop("run", "conv", None, None, PENDING, {})
    assert ledger.checked == ["c1"] and "passed" in note


async def test_stop_check_pass_that_ledger_refuses_is_reported_not_verified():
    ledger = FakeLedger(reject="Workspace changed since verification; run it again")
    result = {"command_completed": True, "returncode": 0, "step_id": "s1"}
    note = await StubStop(ledger, result)._verify_on_stop("run", "conv", None, None, PENDING, {})
    assert ledger.checked == ["c1"] and "could not be recorded" in note and "Workspace changed" in note


async def test_stop_check_reports_each_accepted_and_refused_criterion_with_its_reason():
    pending = [{"id": "c1", "description": "Add works", "check": None, "status": "pending"},
               {"id": "c2", "description": "Sub works", "check": None, "status": "pending"}]
    ledger = FakeLedger(reject={"c2": "Workspace changed since verification; run it again"}, ids=("c1", "c2"))
    result = {"command_completed": True, "returncode": 0, "step_id": "s1"}
    note = await StubStop(ledger, result)._verify_on_stop("run", "conv", None, None, pending, {})
    assert ledger.checked == ["c1", "c2"]
    assert "passed for c1" in note
    assert "c2 (Workspace changed since verification; run it again)" in note
    assert "c1 (" not in note


async def test_stop_check_judges_the_saved_status_not_the_check_reply():
    # The check accepted c1, but the saved checklist no longer shows it verified, so it is not claimed.
    ledger = FakeLedger(stale=("c1",))
    result = {"command_completed": True, "returncode": 0, "step_id": "s1"}
    note = await StubStop(ledger, result)._verify_on_stop("run", "conv", None, None, PENDING, {})
    assert note.endswith("but the result could not be recorded for c1 (the ledger did not record it).")


async def test_criteria_snapshot_is_read_once_per_check_and_off_the_event_loop():
    class CountingLedger(FakeLedger):
        def __init__(self):
            super().__init__()
            self.threads = []

        def criteria(self, run_id):
            self.threads.append(threading.get_ident())
            return super().criteria(run_id)

    ledger = CountingLedger()
    stub = StubStop(ledger, None)
    policy = SimpleNamespace(verification=True)
    reason, unverified = await stub._criteria_gap("run", policy)
    assert reason == "One or more acceptance criteria lack successful verification"
    assert [item["id"] for item in unverified] == ["c1"]
    assert len(ledger.threads) == 1 and ledger.threads[0] != threading.get_ident()
    assert await stub._criteria_gap("run", SimpleNamespace(verification=False)) == (None, [])


def test_nudge_groups_criteria_that_share_a_check_into_one_call_each():
    class Ledger:
        def criterion_command(self, run_id, item):
            return item["check"] or ["shared"]

    unverified = [{"id": "a", "check": ["x"]}, {"id": "b", "check": None},
                  {"id": "c", "check": ["y"]}, {"id": "d", "check": ["x"]}]
    assert _check_groups(Ledger(), "run", unverified) == [["a", "d"], ["b"], ["c"]]


def fake_grader(monkeypatch, result):
    """Replace only the grader's run_verification; every other tool keeps its real behaviour."""
    original = CodingTools.execute

    async def execute(self, name, arguments):
        if name == "run_verification":
            return copy.deepcopy(result)
        return await original(self, name, arguments)

    monkeypatch.setattr(CodingTools, "execute", execute)


@pytest.mark.parametrize("result", [
    pytest.param({"command_completed": True, "returncode": 1, "step_id": "s1", "stderr": "boom"}, id="failed"),
    pytest.param({}, id="empty-dict"),
    pytest.param({"command_completed": True, "returncode": False}, id="garbage"),
    pytest.param({"command_completed": True, "returncode": 0, "timed_out": []}, id="empty-list-timeout"),
    pytest.param(None, id="no-result"),
])
def test_failed_or_unusable_grader_never_completes_the_run(tmp_path, repo, monkeypatch, result):  # noqa: F811
    fake_grader(monkeypatch, result)

    def respond(turn, messages, _):
        if turn == 1:
            return use("apply_patch", patch=PATCH)
        return text("Fixed it.")

    provider, detail = run_task(tmp_path, repo, respond)
    assert detail["run"]["status"] == "incomplete", detail
    assert detail["criteria"][0]["status"] != "verified"
    assert nudges(provider) and all("not complete" in item for item in nudges(provider))


def test_run_with_no_recorded_criteria_never_completes(tmp_path, repo, monkeypatch):  # noqa: F811
    async def no_criteria(self, run_id, provider, goal, config):
        return None

    monkeypatch.setattr(Runtime, "_plan", no_criteria)
    provider, detail = run_task(tmp_path, repo, lambda *_: text("All done."))
    assert detail["run"]["status"] == "incomplete", detail
    assert "No acceptance criteria" in detail["run"]["error"]


def conversation_replies(client, run):
    conversation = client.get(f"/api/runs/{run}").json()["run"]["conversation_id"]
    messages = client.get(f"/api/conversations/{conversation}").json()["messages"]
    return [item["content"] for item in messages if item["role"] == "assistant"]


def test_incomplete_run_publishes_a_summary_instead_of_the_models_claim(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = ScriptedProvider(lambda *_: text("Fixed it."))  # Never changes the code, so the check fails.
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        run = start(client, mode="coding", task_id=task["id"], verification=ADD)
        detail = finish(client, run)
        replies = conversation_replies(client, run)
    assert detail["run"]["status"] == "incomplete" and len(provider.requests) == 3
    assert "Fixed it." not in replies
    assert replies[-1] == f"This run is not complete: {detail['run']['error']}. The task is not done."


def test_budget_cut_run_does_not_publish_its_final_claim(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = ScriptedProvider(lambda turn, *_: use("list_files") if turn == 1 else text("Fixed it."))
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        run = start(client, mode="coding", task_id=task["id"], verification=ADD, budgets={"tool_calls": 1})
        detail = finish(client, run)
        replies = conversation_replies(client, run)
    assert detail["run"]["status"] == "incomplete" and "lack successful verification" in detail["run"]["error"]
    assert "Fixed it." not in replies and replies[-1].startswith("This run is not complete:")


def test_chat_budget_cut_keeps_the_partial_answer_and_marks_the_run_incomplete(tmp_path):
    two_calls = text("", tool_calls=[{"function": {"name": "list_files", "arguments": "{}"}}] * 2)
    provider = ScriptedProvider(lambda turn, *_: two_calls if turn == 1 else
                                text("I located example.ini but could not check the fallback."))
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        run = start(client, budgets={"tool_calls": 1})
        detail = finish(client, run)
        replies = conversation_replies(client, run)
    assert detail["run"]["status"] == "incomplete" and "budget" in detail["run"]["error"].lower()
    assert replies[-1] == ("This run is not complete: Tool call budget exhausted. The task is not done.\n\n"
                           "Partial answer, not verified:\nI located example.ini but could not check the fallback.")


def test_unconfirmed_zero_exit_is_not_done_for_the_model_or_the_live_event(tmp_path, repo, monkeypatch,  # noqa: F811
                                                                           bubblewrap):
    fake_grader(monkeypatch, {"returncode": 0, "stdout": "ok"})  # Exit status 0, but completion is not confirmed.
    seen = []

    def respond(turn, messages, _):
        if turn == 1:
            return use("apply_patch", patch=PATCH)
        if turn == 2:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == 3:
            seen.append(last_tool(messages))
        return text("Fixed it.")

    detail, events = run_with_events(tmp_path, repo, respond)
    assert detail["run"]["status"] == "incomplete"
    [model_view] = seen
    assert "did not confirm" in model_view["error"]
    [started] = [e["data"] for e in events if e["kind"] == "tool_started"
                 and e["data"]["tool"] == "run_verification" and not e["data"].get("harness")]
    [result] = [e["data"] for e in events if e["kind"] == "tool_result"
                and e["data"]["activity_id"] == started["activity_id"]]
    assert result["status"] == "failed"
    [receipt] = [step for step in detail["steps"] if step["id"] == result["step_id"]]
    assert receipt["status"] == "failed"


def test_nudge_asks_for_one_verification_call_per_check(tmp_path, repo, bubblewrap):  # noqa: F811
    criteria = [{"description": "Add works.", "check": ADD},
                {"description": "Sub works.", "check": ["python3", "-c", "import calc; assert calc.sub(5, 3) == 2"]}]
    provider = ScriptedProvider(lambda *_: text("All done."))
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        run = start(client, mode="coding", task_id=task["id"], verification=ADD, criteria=criteria)
        detail = finish(client, run)
    first, second = (item["id"] for item in detail["criteria"])
    [nudge, *_] = nudges(provider)
    assert f"[{first}]; [{second}]" in nudge
    assert f"[{first}, {second}]" not in nudge


def test_coding_run_with_agent_profiles_resolves_to_coding():
    profiles = {"agent_profiles": [{"name": "reader", "config": {}}]}
    assert RunPolicy.for_run("coding", None, profiles) is RunPolicy.CODING
    assert RunPolicy.for_run("coding", "task-1", profiles) is RunPolicy.CODING
    assert RunPolicy.for_run("chat", "task-1", profiles) is RunPolicy.CODING
    assert RunPolicy.for_run("agent_room", None, profiles) is RunPolicy.CONVERSATION
    assert RunPolicy.for_run("room", "task-1", profiles) is RunPolicy.CONVERSATION
    assert RunPolicy.for_run("chat", None, profiles) is RunPolicy.CONVERSATION


def test_coding_run_with_agent_profiles_is_refused_before_it_is_saved(tmp_path):
    # Group members never receive run_verification or check_criterion, so a coding gate could never pass.
    provider = ScriptedProvider(lambda *_: text("All done."))
    store = Store(tmp_path / "horizon.sqlite")
    runtime = Runtime(store, Toolbox(tmp_path), provider, auto_memory=False)
    conversation = store.create_conversation()["id"]
    config = {"agent_profiles": [{"name": "reader", "config": {}}]}
    with pytest.raises(ValueError, match="cannot run coding verification"):
        runtime.start(conversation, "Fix the parser.", mode="coding", config=config)
    assert store.runs(conversation) == [] and provider.requests == []


def test_reply_is_published_under_the_outcome_the_run_finishes_with(tmp_path, monkeypatch):
    # The checklist is read once for the stop decision. A later read that disagrees must not leave a success
    # reply in a run that ends incomplete, so the reply and the run's status come from that one read.
    reads = []

    async def gap(self, run_id, policy):
        reads.append(run_id)
        if len(reads) == 1:
            return None, []
        return "One or more acceptance criteria lack successful verification", [{"id": "c1", "description": "x"}]

    monkeypatch.setattr(Runtime, "_criteria_gap", gap)
    provider = ScriptedProvider(lambda *_: text("Settings verified."))
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        run = start(client)
        detail = finish(client, run)
        replies = conversation_replies(client, run)
    assert len(reads) == 1
    assert detail["run"]["status"] == "completed" and replies[-1] == "Settings verified."


def test_unapproved_criterion_is_not_nudged_toward_a_call_that_cannot_prove_it(tmp_path, repo,  # noqa: F811
                                                                               bubblewrap):
    criteria = [{"description": "Add works", "check": ADD}, "Docs are updated"]

    def respond(turn, messages, _):
        if turn == 1:
            return use("apply_patch", patch=PATCH)
        return text("Fixed it.")

    provider = ScriptedProvider(respond)
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        run = start(client, mode="coding", task_id=task["id"], criteria=criteria)
        detail = finish(client, run)
        replies = conversation_replies(client, run)
    by_text = {item["description"]: item["status"] for item in detail["criteria"]}
    assert by_text == {"Add works": "verified", "Docs are updated": "pending"}
    assert detail["run"]["status"] == "incomplete" and "no approved check" in detail["run"]["error"]
    assert "Docs are updated" in detail["run"]["error"]
    assert not nudges(provider) and len(provider.requests) == 2
    assert replies[-1].startswith("This run is not complete:") and "approved check" in replies[-1]


def test_check_groups_leave_out_criteria_without_an_approved_command():
    class Ledger:
        def criterion_command(self, run_id, item):
            return item["check"]

    unverified = [{"id": "a", "check": ["x"]}, {"id": "b", "check": None}, {"id": "c", "check": ["x"]}]
    assert _check_groups(Ledger(), "run", unverified) == [["a", "c"]]
    assert _check_groups(Ledger(), "run", [{"id": "b", "check": None}]) == []
