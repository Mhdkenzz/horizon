import json

import pytest
from fastapi.testclient import TestClient

from horizon.ade_api import plan_items
from horizon.common import CHECK_REFERENCE
from horizon.ledger import Ledger
from horizon.store import Store

from test_ade import ScriptedProvider, application, finish, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)

ADD = ["python3", "-c", "import calc; assert calc.add(2, 3) == 5"]
SUB = ["python3", "-c", "import calc; assert calc.sub(5, 3) == 2"]


def fixing_add_first(respond):
    """Fix the broken add() before the scripted turns: a run that changes no file cannot verify anything."""
    def scripted(turn, messages, tools):
        if turn == 1:
            return use("replace_text", path="calc.py", before="def add(a, b):\n    return a - b",
                       after="def add(a, b):\n    return a + b")
        return respond(turn - 1, messages, tools)
    return scripted


def test_plan_items_accept_bound_checks_and_reject_bad_shapes():
    assert plan_items(["Adds numbers", {"description": "Subtracts", "check": SUB}]) == [
        "Adds numbers", {"description": "Subtracts", "check": SUB}]
    assert plan_items([{"description": "Same"}, "Same"]) == ["Same"]
    for bad in ([], ["x"] * 7, [{"description": "x", "check": "not argv"}],
                [{"description": "x", "extra": 1}], [{"check": ADD}]):
        with pytest.raises(ValueError):
            plan_items(bad)


def test_coverage_flags_shared_and_missing_checks(tmp_path):
    store = Store(tmp_path / "c.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "m", "coding", "goal", {"verification": ADD})["id"]
    ledger.set_plan(run, ["Adds numbers", "Keeps the API", {"description": "Subtracts", "check": SUB}])
    report = ledger.coverage(run)
    by_text = {item["description"]: item for item in report["criteria"]}
    assert by_text["Subtracts"]["own_check"] and by_text["Subtracts"]["command"] == SUB
    assert by_text["Adds numbers"]["command"] == ADD and by_text["Adds numbers"]["shared_with"] == 1
    assert {item["warning"] for item in report["warnings"]} == {"shared_check"}
    other = store.create_conversation()["id"]
    bare = ledger.start(other, "ollama", "m", "coding", "goal", {})["id"]
    ledger.set_plan(bare, ["Untestable"])
    assert ledger.coverage(bare)["warnings"][0]["warning"] == "no_check"
    ledger.finish(bare, "incomplete")
    chat = ledger.start(other, "ollama", "m", "chat", "goal", {})["id"]
    ledger.set_plan(chat, ["Answered"])
    assert ledger.coverage(chat)["warnings"] == []


def test_saved_results_of_different_checks_say_which_criterion_they_belong_to(tmp_path):
    import asyncio
    import datetime

    from horizon.run_policy import RunPolicy
    from horizon.runtime import Runtime
    from horizon.tools import Toolbox

    store = Store(tmp_path / "c.sqlite")
    runtime = Runtime(store, Toolbox(tmp_path), object(), auto_memory=False, post_task_check=False)
    task = {"id": "t", "repository_id": "repo", "path": str(tmp_path), "repository": str(tmp_path)}

    async def snapshot(_):
        return "revision", True
    runtime._verification_snapshot = snapshot
    runtime.workspaces = type("Workspaces", (), {"task": staticmethod(lambda _: task)})()
    with store._connection() as conn:
        conn.execute("INSERT INTO repositories VALUES ('repo', ?)", (str(tmp_path),))
        conn.execute("INSERT INTO coding_tasks VALUES ('t','repo',?,'revision','b','open',NULL)", (str(tmp_path),))
    run = runtime.ledger.start(store.create_conversation(mode="coding")["id"], "p", "m", "coding", "goal", {}, task_id="t")["id"]
    runtime.ledger.set_plan(run, [{"description": "Adds", "check": ADD}, {"description": "Subtracts", "check": SUB}])
    now = datetime.datetime.now(datetime.timezone.utc)
    for argv in (ADD, SUB):
        command_id, key = runtime._verification_identity("repo", argv)
        step = runtime.ledger.begin_step(run, "tool", "run_verification", None, {})
        runtime.ledger.finish_step(step, "succeeded", {"returncode": 0})
        runtime._save_check_fact("repo", command_id, key, "revision", step, now, True)

    async def told():
        facts = await runtime._saved_check_facts(run, task, {})
        prompt = await runtime._context(run, [{"role": "user", "content": "goal"}], {
            "budgets": {"context_chars": 20_000}, "_policy": RunPolicy.CODING, "_verification_memory": facts})
        return next(item["content"] for item in prompt if CHECK_REFERENCE in item["content"]).split("evidence): ")[1]
    facts = json.JSONDecoder().raw_decode(asyncio.run(told()))[0]
    assert [item["criteria"] for item in facts] == [["Adds"], ["Subtracts"]]


def test_draft_plan_returns_editable_criteria_without_starting_a_run(tmp_path):
    provider = ScriptedProvider(lambda *_: text('["Fix overflow.", "Invented requirement"]'))
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        draft = client.post("/api/plan/draft", json={"content": "Fix overflow. Keep the signature."})
        assert draft.status_code == 200, draft.text
        assert draft.json() == {"criteria": ["Fix overflow."], "source": "model"}
        assert client.post("/api/plan/draft", json={"content": " "}).status_code == 422
        assert client.get("/api/conversations").json()["conversations"] == []


def test_draft_plan_validates_provider_and_model_types(tmp_path):
    with TestClient(application(tmp_path, ScriptedProvider(lambda *_: text("[]"))),
                     base_url="http://127.0.0.1") as client:
        for field in ("provider", "model"):
            response = client.post("/api/plan/draft", json={"content": "Plan this", field: {"invalid": True}})
            assert response.status_code == 422


def test_criterion_bound_to_its_own_check_needs_that_check(tmp_path, repo, bubblewrap):  # noqa: F811
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n\ndef sub(a, b):\n    return a + b\n")
    import subprocess
    from horizon.coding import ENV
    subprocess.check_call(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@localhost",
                           "commit", "-qam", "sub"], env=ENV)
    seen = {}

    def respond(turn, messages, _):
        system = "\n".join(item["content"] for item in messages if item.get("role") in {"system", "developer"})
        criteria = json.JSONDecoder().raw_decode(system.split("Horizon saved checklist: ", 1)[1])[0]
        adds = next(item["id"] for item in criteria if item["description"] == "Adds numbers")
        subs = next(item["id"] for item in criteria if item["description"] == "Subtracts numbers")
        last = next((json.loads(item["content"]) for item in reversed(messages) if item.get("role") == "tool"), None)
        if turn == 1:
            return use("run_verification", criteria=[adds, subs])
        if turn == 2:
            seen["mixed"] = last
            return use("run_verification", criteria=[adds])
        if turn == 3:
            seen["adds_step"] = last["step_id"]
            # The shared command passed; it must not count as evidence for the bound criterion.
            return use("check_criterion", criterion_id=subs, step_id=last["step_id"], note="exit 0")
        if turn == 4:
            seen["wrong_link"] = last
            return use("check_criterion", criterion_id=adds, step_id=seen["adds_step"], note="exit 0")
        if turn == 5:
            return use("run_verification", criteria=[subs])
        if turn == 6:
            seen["subs"] = last
            return text("Subtraction is still broken.")
        return text("done")

    provider = ScriptedProvider(fixing_add_first(respond))
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Make add and sub work.", "mode": "coding", "task_id": task["id"], "verification": ADD,
            "criteria": ["Adds numbers", {"description": "Subtracts numbers", "check": SUB}]})
        assert response.status_code == 200, response.text
        run = response.json()["run"]["id"]
        detail = finish(client, run)
    assert "different checks" in seen["mixed"]["error"]
    assert "did not name this criterion" in seen["wrong_link"]["error"]
    assert seen["subs"]["returncode"] != 0 and seen["subs"]["argv"] == SUB
    assert detail["run"]["status"] == "incomplete"
    coverage = {item["description"]: item for item in detail["coverage"]["criteria"]}
    assert coverage["Adds numbers"]["status"] == "verified"
    assert coverage["Adds numbers"]["evidence_command"] == ADD
    assert coverage["Subtracts numbers"]["status"] == "pending" and coverage["Subtracts numbers"]["own_check"]


def test_duplicate_description_keeps_its_explicit_check():
    assert plan_items(["Subtracts", {"description": "Subtracts", "check": SUB}]) == [
        {"description": "Subtracts", "check": SUB}]
    with pytest.raises(ValueError, match="two different checks"):
        plan_items([{"description": "Subtracts", "check": SUB}, {"description": "Subtracts", "check": ADD}])


def test_chat_runs_refuse_per_criterion_checks(tmp_path):
    with TestClient(application(tmp_path, ScriptedProvider(lambda *_: text())), base_url="http://127.0.0.1") as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Do it.", "criteria": [{"description": "Works", "check": ADD}]})
        assert response.status_code in (409, 422) and "coding task" in response.text


def test_bound_check_without_matching_receipt_cannot_verify_even_outside_coding(tmp_path):
    store = Store(tmp_path / "c.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "m", "chat", "goal", {})["id"]
    ledger.set_plan(run, [{"description": "Subtracts", "check": SUB}])
    step = ledger.begin_step(run, "tool", "list_files", None, {})
    ledger.finish_step(step, "succeeded", {"entries": []})
    criterion = ledger.criteria(run)[0]["id"]
    assert "error" in ledger.check(run, criterion, step, "listed files")


def test_resume_keeps_each_criterions_own_check(tmp_path):
    store = Store(tmp_path / "c.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "m", "coding", "goal", {"verification": ADD})["id"]
    ledger.set_plan(run, ["Adds", {"description": "Subtracts", "check": SUB}])
    ledger.finish(run, "incomplete")
    child = ledger.start(conversation, "ollama", "m", "coding", "goal", {"verification": ADD}, parent_id=run)["id"]
    assert [item["check"] for item in ledger.criteria(child)] == [None, SUB]


def test_refused_mixed_verification_does_not_clear_existing_evidence(tmp_path, repo, bubblewrap):  # noqa: F811
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n\ndef sub(a, b):\n    return a - b\n")
    import subprocess
    from horizon.coding import ENV
    subprocess.check_call(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@localhost",
                           "commit", "-qam", "sub"], env=ENV)
    seen = {}

    def respond(turn, messages, _):
        system = "\n".join(item["content"] for item in messages if item.get("role") in {"system", "developer"})
        criteria = json.JSONDecoder().raw_decode(system.split("Horizon saved checklist: ", 1)[1])[0]
        adds = next(item["id"] for item in criteria if item["description"] == "Adds numbers")
        subs = next(item["id"] for item in criteria if item["description"] == "Subtracts numbers")
        last = next((json.loads(item["content"]) for item in reversed(messages) if item.get("role") == "tool"), None)
        if turn == 1:
            return use("run_verification", criteria=[adds])
        if turn == 2:
            seen["adds_step"] = last["step_id"]
            return use("run_verification", criteria=[adds, subs])
        if turn == 3:
            seen["mixed"] = last
            return use("check_criterion", criterion_id=adds, step_id=seen["adds_step"], note="exit 0")
        if turn == 4:
            seen["link"] = last
            return use("run_verification", criteria=[subs])
        if turn == 5:
            return use("check_criterion", criterion_id=subs, step_id=last["step_id"], note="exit 0")
        return text("done")

    app = application(tmp_path, ScriptedProvider(fixing_add_first(respond)))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Make add and sub work.", "mode": "coding", "task_id": task["id"], "verification": ADD,
            "criteria": ["Adds numbers", {"description": "Subtracts numbers", "check": SUB}]}).json()["run"]["id"]
        detail = finish(client, run)
    assert "different checks" in seen["mixed"]["error"]
    assert seen["link"].get("verified"), seen["link"]
    assert detail["run"]["status"] == "completed", detail["run"]


def test_continuation_inherits_checks_only_for_the_same_task_and_mode(tmp_path, repo):  # noqa: F811
    from horizon.coding import Workspaces
    store = Store(tmp_path / "c.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    repository = workspaces.register(repo)["id"]
    t1, t2 = workspaces.create(repository)["id"], workspaces.create(repository)["id"]
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "m", "coding", "goal", {"verification": ADD}, task_id=t1)["id"]
    ledger.set_plan(run, [{"description": "Subtracts", "check": SUB}])
    ledger.finish(run, "incomplete")
    chat = ledger.start(conversation, "ollama", "m", "chat", "goal", {}, parent_id=run)["id"]
    assert ledger.criteria(chat) == []
    ledger.finish(chat, "incomplete")
    other = ledger.start(conversation, "ollama", "m", "coding", "goal", {}, parent_id=chat, task_id=t2)["id"]
    assert ledger.criteria(other) == []
    ledger.finish(other, "incomplete")
    fresh = ledger.start(conversation, "ollama", "m", "coding", "goal", {"criteria": ["New"]},
                         parent_id=other, task_id=t2)["id"]
    assert ledger.criteria(fresh) == []


def test_coding_conversation_accepts_checks_without_repeating_mode(tmp_path, repo):  # noqa: F811
    with TestClient(application(tmp_path, ScriptedProvider(lambda *_: text())), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        thread = client.post("/api/conversations", json={"mode": "coding"}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Fix it.", "task_id": task["id"], "criteria": [{"description": "Works", "check": ADD}]})
        assert response.status_code == 200, response.text


def _verify_run(tmp_path, repo, sub_body, script, profile=None, content="Make add and sub work."):
    """Run a coding task with an unbound 'Adds numbers' criterion and a bound 'Subtracts numbers' one."""
    import subprocess
    from horizon.coding import ENV
    (repo / "calc.py").write_text(f"def add(a, b):\n    return a - b\n\ndef sub(a, b):\n    return {sub_body}\n")
    subprocess.check_call(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@localhost",
                           "commit", "-qam", "sub"], env=ENV)
    seen = {"tools": [], "results": []}

    def respond(turn, messages, tools):
        if tools:
            seen["tools"] = [item["function"]["name"] for item in tools]
        system = "\n".join(item["content"] for item in messages if item.get("role") in {"system", "developer"})
        criteria = json.JSONDecoder().raw_decode(system.split("Horizon saved checklist: ", 1)[1])[0]
        ids = {item["description"]: item["id"] for item in criteria}
        last = next((json.loads(item["content"]) for item in reversed(messages) if item.get("role") == "tool"), None)
        if turn > 1:  # Turn 1 sees only the result of the edit that fixes add().
            seen["results"].append(last)
        step = script(turn, ids, last)
        return step if step is not None else text("done")

    provider = ScriptedProvider(fixing_add_first(respond))
    if profile is not None:
        provider.profile = profile
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = client.post(f"/api/conversations/{thread}/runs", json={
            "content": content, "mode": "coding", "task_id": task["id"], "verification": ADD,
            "criteria": ["Adds numbers", {"description": "Subtracts numbers", "check": SUB}]}).json()["run"]["id"]
        detail = finish(client, run)
    status = {item["description"]: item["status"] for item in detail["coverage"]["criteria"]}
    return seen, status, detail


def test_passing_bound_check_verifies_its_criterion_in_one_step(tmp_path, repo, bubblewrap):  # noqa: F811
    def script(turn, ids, last):
        return use("run_verification", criteria=[ids["Subtracts numbers"]]) if turn == 1 else None

    seen, status, detail = _verify_run(tmp_path, repo, "a - b", script)
    assert len(seen["results"][0]["verified_criteria"]) == 1
    # The model's own run verified only its bound criterion; "Adds numbers" is verified afterwards by the
    # harness's verify-on-stop check (shared verification command), not by this one-step path.
    assert status == {"Adds numbers": "verified", "Subtracts numbers": "verified"}


def test_failing_bound_check_verifies_nothing(tmp_path, repo, bubblewrap):  # noqa: F811
    def script(turn, ids, last):
        return use("run_verification", criteria=[ids["Subtracts numbers"]]) if turn == 1 else None

    seen, status, detail = _verify_run(tmp_path, repo, "a + b", script)
    assert seen["results"][0]["returncode"] != 0 and "verified_criteria" not in seen["results"][0]
    assert status["Subtracts numbers"] == "pending"


def test_unbound_criterion_still_needs_check_criterion(tmp_path, repo, bubblewrap):  # noqa: F811
    def script(turn, ids, last):
        if turn == 1:
            return use("run_verification", criteria=[ids["Adds numbers"]])
        if turn == 2:
            assert "verified_criteria" not in last
            return use("check_criterion", criterion_id=ids["Adds numbers"], step_id=last["step_id"], note="exit 0")
        return None

    seen, status, detail = _verify_run(tmp_path, repo, "a - b", script)
    assert status["Adds numbers"] == "verified"


def test_tools_allow_filters_schemas_and_rejects_other_calls(tmp_path, repo, bubblewrap):  # noqa: F811
    from horizon.profiles import ModelProfile

    def script(turn, ids, last):
        return use("apply_patch", patch="x") if turn == 1 else None

    profile = ModelProfile("t", tools_allow=("read_file", "run_verification"))
    seen, status, detail = _verify_run(tmp_path, repo, "a - b", script, profile)
    assert set(seen["tools"]) == {"read_file", "run_verification", "read_artifact"}
    assert "not exposed" in seen["results"][0]["error"]


def test_no_allowlist_exposes_every_tool(tmp_path, repo, bubblewrap):  # noqa: F811
    seen, *_ = _verify_run(tmp_path, repo, "a - b", lambda *_: None)
    assert {"apply_patch", "replace_text", "list_files", "check_criterion", "workspace_status"} <= set(seen["tools"])
    assert "write_file" not in seen["tools"]  # A diff can already create files.


def test_small_profile_allowlist_and_validation(tmp_path):
    from horizon.profiles import resolve_profile
    small = set(resolve_profile("ollama", "qwen3:4b").tools_allow)
    assert {"check_criterion", "write_file", "replace_text"} <= small and "apply_patch" not in small
    assert resolve_profile("ollama", "qwen2.5-coder:32b").tools_allow is None
    assert resolve_profile("codex", "gpt-5").tools_allow is None
    path = tmp_path / "p.json"
    path.write_text(json.dumps([{"provider": "ollama", "tools_allow": ["read_file"]}]))
    assert resolve_profile("ollama", "x", {"HORIZON_MODEL_PROFILES": str(path)}).tools_allow == ("read_file",)
    path.write_text(json.dumps([{"provider": "ollama", "tools_allow": "read_file"}]))
    with pytest.raises(ValueError, match="tools_allow"):
        resolve_profile("ollama", "x", {"HORIZON_MODEL_PROFILES": str(path)})


def test_small_model_keeps_skill_and_artifact_tools_when_they_are_in_play(tmp_path, repo, bubblewrap):  # noqa: F811
    from horizon.profiles import resolve_profile
    profile = resolve_profile("ollama", "qwen3:4b")
    seen, *_ = _verify_run(tmp_path, repo, "a - b", lambda *_: None, profile,
                           content="Use the horizon cli skill to make add and sub work.")
    assert {"load_skill", "read_artifact", "write_file", "replace_text"} <= set(seen["tools"])
    assert "apply_patch" not in seen["tools"]
    assert "web_fetch" not in seen["tools"] and "workspace_status" not in seen["tools"]
    (tmp_path / "plain").mkdir()
    seen, *_ = _verify_run(tmp_path / "plain", repo, "a  -  b", lambda *_: None, profile)
    assert "load_skill" in seen["tools"] and "read_artifact" in seen["tools"]


@pytest.mark.parametrize("allow", [[], ["read_file", "nope"], ["write_files"]])
def test_tools_allow_must_be_non_empty_and_known(tmp_path, allow):
    from horizon.profiles import resolve_profile
    path = tmp_path / "p.json"
    path.write_text(json.dumps([{"provider": "ollama", "tools_allow": allow}]))
    with pytest.raises(ValueError, match="tools_allow"):
        resolve_profile("ollama", "x", {"HORIZON_MODEL_PROFILES": str(path)})
