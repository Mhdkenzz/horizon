import json
from dataclasses import replace

from fastapi.testclient import TestClient

from horizon.profiles import resolve_profile

from test_ade import PATCH, ScriptedProvider, application, finish, start, text, use
from test_ade import bubblewrap  # noqa: F401,F811  (fixture)
from test_recovery import repo  # noqa: F401,F811  (fixture)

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
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        run = start(client, mode="coding", task_id=task["id"], verification=ADD, **payload)
        detail = finish(client, run)
        return detail, client.app.state.store.events(run)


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
