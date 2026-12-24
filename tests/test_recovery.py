import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from horizon.coding import Workspaces, git as horizon_git
from horizon.ledger import Ledger
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox

from test_ade import ScriptedProvider, application, git, text


def interrupted_run_with_unknown_write(tmp_path):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "test-model", "chat", "do task", {})["id"]
    step = ledger.begin_step(run, "tool", "write_file", None, {"path": "a", "fingerprint": "f"}, mutates=True)
    ledger.recover()
    return store, ledger, run, step


def test_unknown_mutation_blocks_resume_until_a_person_resolves_it(tmp_path):
    store, ledger, run, step = interrupted_run_with_unknown_write(tmp_path)
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()))
    assert [item["step_id"] for item in ledger.uncertain_steps(run)] == [step]
    with pytest.raises(ValueError, match=step):
        runtime.resume(run)
    with pytest.raises(ValueError, match="applied or not_applied"):
        ledger.resolve_step(run, step, "maybe")
    resolved = ledger.resolve_step(run, step, "applied", "File a exists with the expected text")
    assert resolved["resolution"] == "applied"
    assert ledger.steps(run)[0]["status"] == "succeeded"
    assert ledger.uncertain_steps(run) == []
    assert "step_resolved" in [event["kind"] for event in store.events(run)]
    with pytest.raises(ValueError, match="unknown outcome can be resolved"):
        ledger.resolve_step(run, step, "not_applied")
    assert ledger.resolve_step(run, "missing-step", "applied") is None


def test_step_cannot_be_resolved_while_its_run_is_active(tmp_path):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "test-model", "chat", "do task", {})["id"]
    step = ledger.begin_step(run, "tool", "write_file", None, {"path": "a"}, mutates=True)
    with pytest.raises(ValueError, match="Wait for the run"):
        ledger.resolve_step(run, step, "not_applied")


def test_resolution_api_and_cli_unblock_resume(tmp_path):
    provider = ScriptedProvider(lambda *_: text("finished"))
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        ledger = app.state.ledger
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = ledger.start(thread, "ollama", "test-model", "chat", "do task", {"budgets": {
            "tool_calls": 4, "model_turns": 12, "seconds": 180, "context_chars": 24000,
            "verification_seconds": 60}})["id"]
        step = ledger.begin_step(run, "tool", "write_file", None, {"path": "a"}, mutates=True)
        ledger.recover()
        assert client.post(f"/api/runs/{run}/resume").status_code == 409
        assert client.get(f"/api/runs/{run}/uncertain").json()["steps"][0]["step_id"] == step
        bad = client.post(f"/api/runs/{run}/steps/{step}/resolution", json={"outcome": "unsure"})
        assert bad.status_code == 409
        done = client.post(f"/api/runs/{run}/steps/{step}/resolution", json={"outcome": "not_applied"})
        assert done.status_code == 200, done.text
        assert client.post(f"/api/runs/{run}/resume").status_code == 200


def test_reconcile_cleans_only_recorded_horizon_worktrees(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    root = tmp_path / "isolated"
    workspaces = Workspaces(store, root)
    repository = workspaces.register(repo)
    vanished = workspaces.create(repository["id"])
    closed = workspaces.create(repository["id"])
    interrupted = workspaces.create(repository["id"])
    horizon_git(repo, "worktree", "remove", "--force", vanished["path"])
    # A closed task retains its worktree; startup must not remove it.
    store._transaction(lambda c: c.execute("UPDATE coding_tasks SET status='discarded' WHERE id=?", (closed["id"],)))
    # A crash after `git worktree add` but before the task was marked open.
    store._transaction(lambda c: c.execute("UPDATE coding_tasks SET status='creating' WHERE id=?",
                                           (interrupted["id"],)))
    # A person's own worktree of the same repository under the root is not Horizon's to delete.
    manual = root / "my-own-checkout"
    horizon_git(repo, "worktree", "add", "--detach", str(manual), "HEAD")
    (manual / "calc.py").write_text("# uncommitted work\n")

    report = workspaces.reconcile()

    assert report["missing"] == [vanished["id"]]
    assert workspaces.task(vanished["id"])["status"] == "missing"
    assert report["cleaned"] == [interrupted["id"]]
    assert Path(closed["path"]).exists() and not Path(interrupted["path"]).exists()
    assert report["abandoned"] == [interrupted["id"]]
    assert workspaces.task(interrupted["id"])["status"] == "failed"
    assert report["unrecorded"] == ["my-own-checkout"]
    assert (manual / "calc.py").read_text() == "# uncommitted work\n"
    assert "a - b" in (repo / "calc.py").read_text()
    again = workspaces.reconcile()
    assert again["cleaned"] == again["missing"] == again["abandoned"] == again["errors"] == []


def test_reconcile_never_follows_a_symlink_from_a_closed_task(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    assert workspaces.decide(task["id"], "discarded")["status"] == "discarded"
    old_path = Path(task["path"])
    horizon_git(repo, "worktree", "remove", "--force", str(old_path))
    precious = tmp_path / "precious"
    horizon_git(repo, "worktree", "add", "--detach", str(precious), "HEAD")
    (precious / "calc.py").write_text("# keep me\n")
    old_path.symlink_to(precious)
    report = workspaces.reconcile()
    assert report["cleaned"] == report["errors"] == []
    assert (precious / "calc.py").read_text() == "# keep me\n"


def _replay(tmp_path, statuses):
    """Record identical write_file attempts with the given outcomes, then replay the call on resume."""
    import asyncio
    import hashlib
    from horizon.ledger import encode
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    run = ledger.start(conversation, "ollama", "m", "chat", "do task", {})["id"]
    args = {"path": "a", "content": "x"}
    fingerprint = hashlib.sha256(encode(dict(sorted(args.items()))).encode()).hexdigest()
    for status in statuses:
        step = ledger.begin_step(run, "tool", "write_file", None, {"path": "a", "fingerprint": fingerprint},
                                 mutates=True)
        if status in ("succeeded", "failed"):
            ledger.finish_step(step, status, {"path": "a"} if status == "succeeded" else {"error": "no"})
    ledger.recover()
    for step in ledger.uncertain_steps(run):
        ledger.resolve_step(run, step["step_id"], statuses[-1])
    (tmp_path / "a").write_text("x")
    calls = []

    class Tools(Toolbox):
        async def execute(self, name, arguments):
            calls.append(name)
            return {"path": "a", "bytes_written": 1}

    runtime = Runtime(store, Tools(tmp_path), ScriptedProvider(lambda *_: text()))
    child = ledger.start(conversation, "ollama", "m", "chat", "do task", {}, parent_id=run)["id"]
    result = asyncio.run(runtime._tool(child, "write_file", args, None, None, Tools(tmp_path)))
    return calls, result


def test_not_applied_resolution_lets_an_identical_call_run_again(tmp_path):
    calls, result = _replay(tmp_path, ["succeeded", "not_applied"])
    assert calls == ["write_file"] and not result.get("recovered")


def test_ordinary_failure_after_success_keeps_the_success_receipt(tmp_path):
    calls, result = _replay(tmp_path, ["succeeded", "failed"])
    assert calls == [] and result["recovered"]


def test_applied_resolution_reuses_the_receipt(tmp_path):
    calls, result = _replay(tmp_path, ["applied"])
    assert calls == [] and result["recovered"]


def test_reconcile_spares_a_persons_checkout_at_a_reused_task_path(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    assert workspaces.decide(task["id"], "discarded")["status"] == "discarded"
    horizon_git(repo, "worktree", "remove", "--force", task["path"])
    horizon_git(repo, "worktree", "add", "--detach", task["path"], "HEAD")
    (Path(task["path"]) / "calc.py").write_text("# my edits\n")
    report = workspaces.reconcile()
    assert report["cleaned"] == report["errors"] == []
    assert (Path(task["path"]) / "calc.py").read_text() == "# my edits\n"


def test_repeated_accept_spares_a_persons_checkout_at_the_old_path(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    (Path(task["path"]) / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    digest = workspaces.review(task["id"])["digest"]
    assert workspaces.decide(task["id"], "accepted", digest)["status"] == "accepted"
    assert Path(task["path"]).exists()
    horizon_git(repo, "worktree", "remove", "--force", task["path"])
    horizon_git(repo, "worktree", "add", "--detach", task["path"], "HEAD")
    (Path(task["path"]) / "notes.txt").write_text("mine")
    assert workspaces.decide(task["id"], "accepted", digest)["status"] == "accepted"
    assert (Path(task["path"]) / "notes.txt").read_text() == "mine"


def test_accept_and_discard_preserve_ignored_and_staged_changes(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    (repo / ".gitignore").write_text(".private-note\n")
    git(repo, "add", ".gitignore")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "ignore private note")
    repository = workspaces.register(repo)["id"]

    accepted = workspaces.create(repository)
    accepted_path = Path(accepted["path"])
    (accepted_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (accepted_path / ".private-note").write_text("keep this")
    assert git(accepted_path, "check-ignore", ".private-note")
    horizon_git(accepted_path, "add", "--", "calc.py")
    (accepted_path / "staged-only.txt").write_text("keep staged")
    horizon_git(accepted_path, "add", "--", "staged-only.txt")
    (accepted_path / "staged-only.txt").unlink()
    review = workspaces.review(accepted["id"])
    assert workspaces.decide(accepted["id"], "accepted", review["digest"])["status"] == "accepted"
    assert accepted_path.exists()
    assert (accepted_path / ".private-note").read_text() == "keep this"
    assert git(accepted_path, "diff", "--cached", "--", "staged-only.txt")

    discarded = workspaces.create(repository)
    discarded_path = Path(discarded["path"])
    (discarded_path / ".private-note").write_text("also keep")
    assert git(discarded_path, "check-ignore", ".private-note")
    (discarded_path / "staged-only.txt").write_text("staged")
    horizon_git(discarded_path, "add", "--", "staged-only.txt")
    assert workspaces.decide(discarded["id"], "discarded")["status"] == "discarded"
    assert discarded_path.exists()
    assert (discarded_path / ".private-note").read_text() == "also keep"
    assert (discarded_path / "staged-only.txt").read_text() == "staged"


def test_approval_digest_is_bound_to_exact_tree_bytes(tmp_path, repo, monkeypatch):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    path = Path(task["path"])
    (path / "calc.py").write_bytes(b"def add(a, b):\n    return a + b\n")
    review = workspaces.review(task["id"])

    original_snapshot = workspaces._snapshot

    def changed_snapshot(current):
        diff, tree = original_snapshot(current)
        return diff, tree[:-1] + ("0" if tree[-1] != "0" else "1")

    monkeypatch.setattr(workspaces, "_snapshot", changed_snapshot)
    with pytest.raises(ValueError, match="changed"):
        workspaces.decide(task["id"], "accepted", review["digest"])
    assert workspaces.task(task["id"])["status"] == "open"
    assert not git(repo, "branch", "--list", task["branch"])


def test_post_review_edit_invalidates_approval_without_losing_edit(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    path = Path(task["path"])
    (path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    review = workspaces.review(task["id"])
    (path / "after-review.txt").write_text("retain")
    with pytest.raises(ValueError, match="changed"):
        workspaces.decide(task["id"], "accepted", review["digest"])
    assert (path / "after-review.txt").read_text() == "retain"
    assert workspaces.task(task["id"])["status"] == "open"


def test_receipts_from_another_task_are_not_reused(tmp_path, repo):
    import asyncio
    import hashlib
    from horizon.ledger import encode
    store = Store(tmp_path / "l.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    repository = workspaces.register(repo)["id"]
    a, b = workspaces.create(repository)["id"], workspaces.create(repository)["id"]
    conversation = store.create_conversation()["id"]
    args = {"path": "calc.py", "before": "a - b", "after": "a + b"}
    fingerprint = hashlib.sha256(encode(dict(sorted(args.items()))).encode()).hexdigest()
    first = ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=a)["id"]
    step = ledger.begin_step(first, "tool", "replace_text", None, {"fingerprint": fingerprint}, mutates=True)
    ledger.finish_step(step, "succeeded", {"path": "calc.py"})
    ledger.finish(first, "incomplete")
    second = ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=b, parent_id=first)["id"]
    calls = []

    class Tools(Toolbox):
        async def execute(self, name, arguments):
            calls.append(name)
            return {"path": "calc.py"}

    runtime = Runtime(store, Tools(tmp_path), ScriptedProvider(lambda *_: text()), workspaces=workspaces)
    result = asyncio.run(runtime._tool(second, "replace_text", args, None, None, Tools(tmp_path)))
    assert calls == ["replace_text"] and not result.get("recovered")


def test_absolute_path_edit_reuses_the_relative_receipt(tmp_path, repo):
    import asyncio
    from horizon.coding import CodingTools
    store = Store(tmp_path / "l.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    conversation = store.create_conversation()["id"]
    toolbox = CodingTools(task["path"], [])
    runtime = Runtime(store, toolbox, ScriptedProvider(lambda *_: text()), workspaces=workspaces)
    edit = {"before": "a - b", "after": "a + b"}
    first = ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=task["id"])["id"]
    done = asyncio.run(runtime._tool(first, "replace_text", {**edit, "path": task["path"] + "/calc.py"},
                                     None, None, toolbox))
    assert done["path"] == "calc.py" and ledger.steps(first)[-1]["input"]["path"] == "calc.py"
    ledger.finish(first, "incomplete")
    second = ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=task["id"], parent_id=first)["id"]
    again = asyncio.run(runtime._tool(second, "replace_text", {**edit, "path": "calc.py"}, None, None, toolbox))
    assert again.get("recovered")


def test_relative_alias_of_an_overwritten_file_is_not_recovered(tmp_path, repo):
    import asyncio
    from horizon.coding import CodingTools
    store = Store(tmp_path / "l.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    conversation = store.create_conversation()["id"]
    toolbox = CodingTools(task["path"], [])
    runtime = Runtime(store, toolbox, ScriptedProvider(lambda *_: text()), workspaces=workspaces)
    live = Path(task["path"]) / "calc.py"
    first = ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=task["id"])["id"]
    edit = {"before": "a - b", "after": "a + b"}
    asyncio.run(runtime._tool(first, "replace_text", {**edit, "path": str(live)}, None, None, toolbox))
    ledger.finish(first, "incomplete")
    second = ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=task["id"], parent_id=first)["id"]
    asyncio.run(runtime._tool(second, "replace_text", {"before": "a + b", "after": "a * b", "path": "./calc.py"},
                              None, None, toolbox))
    ledger.finish(second, "incomplete")
    third = ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=task["id"], parent_id=second)["id"]
    again = asyncio.run(runtime._tool(third, "replace_text", {**edit, "path": str(live)}, None, None, toolbox))
    # The second edit replaced the first, so the retry must run again rather than report the first as recovered.
    assert not again.get("recovered") and "a * b" in live.read_text(encoding="utf-8")


def _task_runtime(tmp_path, repo):
    from horizon.coding import CodingTools
    store = Store(tmp_path / "l.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    conversation = store.create_conversation()["id"]
    toolbox = CodingTools(task["path"], [])
    runtime = Runtime(store, toolbox, ScriptedProvider(lambda *_: text()), workspaces=workspaces)

    def begin(parent=None):
        return ledger.start(conversation, "ollama", "m", "coding", "g", {}, task_id=task["id"], parent_id=parent)["id"]

    def edit(run_id, before, after):
        import asyncio
        return asyncio.run(runtime._tool(run_id, "replace_text", {"path": "calc.py", "before": before, "after": after},
                                         None, None, toolbox))
    return ledger, begin, edit, Path(task["path"]) / "calc.py"


def test_receipt_is_not_reused_after_this_run_overwrote_the_edit(tmp_path, repo):
    ledger, begin, edit, live = _task_runtime(tmp_path, repo)
    first = begin()
    edit(first, "a - b", "a + b")
    ledger.finish(first, "incomplete")
    second = begin(first)
    assert edit(second, "a - b", "a + b").get("recovered")  # still in place, so nothing is repeated
    edit(second, "a + b", "a - b")
    again = edit(second, "a - b", "a + b")
    assert "error" not in again and not again.get("recovered")
    assert "a + b" in live.read_text(encoding="utf-8")


def test_receipt_is_reused_when_an_unrelated_edit_left_the_change_in_place(tmp_path, repo):
    ledger, begin, edit, live = _task_runtime(tmp_path, repo)
    anchor, inserted = "    return a - b", "    # checked\n    return a - b"
    first = begin()
    edit(first, anchor, inserted)
    ledger.finish(first, "incomplete")
    second = begin(first)
    edit(second, "def add(a, b):", "def add(a, b):  # sum")
    assert edit(second, anchor, inserted).get("recovered")
    assert live.read_text(encoding="utf-8").count("# checked") == 1


def test_receipt_saved_under_an_older_path_spelling_is_still_matched(tmp_path, repo):
    import hashlib
    from horizon.ledger import encode
    ledger, begin, edit, live = _task_runtime(tmp_path, repo)
    anchor, inserted = "    return a - b", "    # checked\n    return a - b"
    first = begin()
    # Before paths had one spelling, the fingerprint was taken from the path exactly as the model wrote it.
    args = {"path": "./calc.py", "before": anchor, "after": inserted}
    step = ledger.begin_step(first, "tool", "replace_text", None, {
        "path": "./calc.py", "fingerprint": hashlib.sha256(encode(dict(sorted(args.items()))).encode()).hexdigest()},
        mutates=True)
    live.write_text(live.read_text(encoding="utf-8").replace(anchor, inserted), encoding="utf-8")
    ledger.finish_step(step, "succeeded", {"path": "calc.py"})
    ledger.finish(first, "incomplete")
    assert edit(begin(first), anchor, inserted).get("recovered")
    assert live.read_text(encoding="utf-8").count("# checked") == 1


def test_an_edit_outlives_repeated_cancellation_and_its_outcome_is_recorded(tmp_path, repo):
    import asyncio
    import threading
    from horizon.coding import CodingTools
    ledger, begin, _, live = _task_runtime(tmp_path, repo)
    started, release = threading.Event(), threading.Event()

    def slow_guard():
        started.set()
        assert release.wait(10)

    async def go():
        toolbox = CodingTools(live.parent, [], workspace_guard=slow_guard)
        runtime = Runtime(ledger.store, toolbox, ScriptedProvider(lambda *_: text()))
        run = begin()
        call = asyncio.create_task(runtime._tool(run, "replace_text", {
            "path": "calc.py", "before": "a - b", "after": "a + b"}, None, None, toolbox))
        assert await asyncio.to_thread(started.wait, 10)
        for _ in range(3):  # Stop, then the run's time limit, then shutdown.
            call.cancel()
            await asyncio.sleep(0.02)
            assert not call.done()  # The run is not over while the file can still change.
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await call
        return ledger.steps(run)[-1]

    step = asyncio.run(go())
    assert "a + b" in live.read_text(encoding="utf-8")
    assert step["status"] == "succeeded" and step["result"]["path"] == "calc.py"


def test_check_refuses_a_worktree_edited_while_it_waited_and_hashes_only_valid_requests(tmp_path, repo, monkeypatch):
    import horizon.ledger as ledger_module
    ledger, begin, _, live = _task_runtime(tmp_path, repo)
    run = begin()
    ledger.set_plan(run, ["Works"])
    [criterion] = ledger.criteria(run)
    command = ["true"]
    monkeypatch.setattr(ledger, "criterion_command", lambda *_: command)
    step = ledger.begin_step(run, "tool", "run_verification", None, {"criteria": [criterion["id"]], "command": command})
    ledger.finish_step(step, "succeeded", {"workspace_stable": True,
                                           "worktree_digest": ledger_module.worktree_digest(live.parent)})
    hashes, original = [], ledger_module.worktree_digest
    monkeypatch.setattr(ledger_module, "worktree_digest", lambda path: hashes.append(path) or original(path))
    assert "error" in ledger.check(run, "missing", step, "n") and "error" in ledger.check(run, criterion["id"], "no", "n")
    assert hashes == []

    transaction = ledger.store._transaction

    def edited_while_waiting(function):
        live.write_text("changed\n", encoding="utf-8")
        return transaction(function)
    monkeypatch.setattr(ledger.store, "_transaction", edited_while_waiting)
    assert "Workspace changed" in ledger.check(run, criterion["id"], step, "n")["error"]
    with ledger.store._connection() as conn:
        row = conn.execute("SELECT status,evidence FROM criteria WHERE id=?", (criterion["id"],)).fetchone()
    assert (row["status"], row["evidence"]) == ("pending", None)


def test_replace_text_runs_the_workspace_guard_off_the_event_loop(tmp_path, repo):
    import asyncio
    import threading
    from horizon.coding import CodingTools
    threads = []
    box = CodingTools(repo, [], workspace_guard=lambda: threads.append(threading.current_thread()))
    result = asyncio.run(box.execute("replace_text", {"path": "calc.py", "before": "a - b", "after": "a + b"}))
    assert "error" not in result and threads and threading.main_thread() not in threads


def test_patch_receipt_records_quoted_and_plain_paths():
    from horizon.runtime import Runtime as R
    patch = ('diff --git "a/caf\\303\\251.txt" "b/caf\\303\\251.txt"\n--- "a/caf\\303\\251.txt"\n'
             '+++ "b/caf\\303\\251.txt"\n@@ -1 +1 @@\n-a\n+b\n--- /dev/null\n+++ b/new.txt\n')
    assert R._logged_arguments("apply_patch", {"patch": patch})["paths"] == ["café.txt", "new.txt"]
    tabbed = '--- "a/x\\ty.txt"\n+++ "b/x\\ty.txt"\n--- "a/naïve.txt"\n'
    assert R._logged_arguments("apply_patch", {"patch": tabbed})["paths"] == ["naïve.txt", "x\ty.txt"]


def test_applied_resolution_of_an_edit_invalidates_earlier_verification(tmp_path):
    store, ledger, run, step = interrupted_run_with_unknown_write(tmp_path)
    ledger.set_plan(run, ["Works"])
    with store._connection() as conn:
        conn.execute("UPDATE criteria SET status='verified', evidence='x' WHERE run_id=?", (run,))
    ledger.resolve_step(run, step, "applied")
    assert ledger.criteria(run)[0]["status"] == "pending"


def test_uncertain_endpoint_accepts_any_uuid_spelling(tmp_path):
    provider = ScriptedProvider(lambda *_: text())
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        ledger = app.state.ledger
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = ledger.start(thread, "ollama", "m", "chat", "do task", {})["id"]
        ledger.begin_step(run, "tool", "write_file", None, {"path": "a"}, mutates=True)
        ledger.recover()
        assert len(client.get(f"/api/runs/{run.replace('-', '')}/uncertain").json()["steps"]) == 1
        assert client.get("/api/coding/reconcile").json()["report"]["errors"] == []


def test_closed_or_missing_workspace_cannot_start_a_coding_run(tmp_path, repo):
    provider = ScriptedProvider(lambda *_: text())
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        assert client.post(f"/api/coding/tasks/{task['id']}/decision", json={"decision": "discarded", "confirm": True}).status_code == 200
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Fix it.", "mode": "coding", "task_id": task["id"], "criteria": ["Fixed"]})
        assert response.status_code in (409, 422) and "discarded" in response.text


def test_run_history_and_export_cover_the_whole_lineage(tmp_path):
    provider = ScriptedProvider(lambda *_: text("finished"))
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        ledger = app.state.ledger
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = ledger.start(thread, "ollama", "test-model", "chat", "do task", {"budgets": {
            "tool_calls": 4, "model_turns": 12, "seconds": 180, "context_chars": 24000,
            "verification_seconds": 60}})["id"]
        ledger.set_plan(run, ["Task is done"])
        ledger.finish(run, "incomplete")
        child = client.post(f"/api/runs/{run}/resume").json()["run"]["id"]
        from test_ade import finish
        finish(client, child)
        history = client.get(f"/api/conversations/{thread}/runs").json()["runs"]
        assert [item["id"] for item in history] == [child, run]
        assert history[0]["parent_id"] == run and history[1]["criteria"] == 1
        exported = client.get(f"/api/runs/{child}/export").json()
        assert exported["format"] == "horizon-run-export/1"
        assert [item["run"]["id"] for item in exported["lineage"]] == [run, child]
        assert all(item["events"] and "coverage" in item for item in exported["lineage"])
        assert client.get("/api/conversations/not-a-uuid/runs").status_code == 400


def test_run_export_includes_redacted_artifacts_and_flags_size_omissions(tmp_path, monkeypatch):
    app = application(tmp_path, ScriptedProvider(lambda *_: text("finished")))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        conversation = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        ledger = app.state.ledger
        run = ledger.start(conversation, "ollama", "test-model", "chat", "inspect", {})["id"]
        step = ledger.begin_step(run, "tool", "run_command", None, {"command": "diagnose"})
        ledger.finish_step(step, "succeeded", {"artifact": True}, artifact={
            "stdout": "full diagnostic output", "api_key": "abcdefghijklmnop1234"})
        ledger.finish(run, "completed")

        exported = client.get(f"/api/runs/{run}/export").json()["lineage"][0]
        artifact = exported["artifacts"][step]
        assert artifact["stdout"] == "full diagnostic output"
        assert artifact["api_key"] == "[redacted]"
        assert "artifacts_omitted" not in exported

        monkeypatch.setattr("horizon.ade_api.MAX_EXPORT_ARTIFACT_BYTES", 1)
        limited = client.get(f"/api/runs/{run}/export").json()["lineage"][0]
        assert step not in limited["artifacts"]
        assert limited["artifacts_omitted"] == {
            "step_ids": [step], "reason": "size_limit", "limit_bytes": 1}


def test_a_late_step_result_cannot_overwrite_a_persons_resolution(tmp_path):
    from horizon.ledger import RunInactive
    store, ledger, run, step = interrupted_run_with_unknown_write(tmp_path)
    ledger.resolve_step(run, step, "not_applied", "checked the file")
    # The worker that lost the run finishes its edit afterwards.
    with pytest.raises(RunInactive):
        ledger.finish_step(step, "succeeded", {"path": "a"})
    kept = next(item for item in ledger.steps(run) if item["id"] == step)
    assert kept["status"] == "failed" and kept["result"]["resolution"] == "not_applied"


def test_reconcile_keeps_an_unmarked_checkout_holding_ignored_files(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    (repo / ".gitignore").write_text(".env\n")
    git(repo, "add", ".gitignore")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "ignore")
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    # A crash before the ownership marker was written, then someone left a secret file there.
    admin = Path(horizon_git(Path(task["path"]), "rev-parse", "--path-format=absolute", "--git-dir").strip())
    (admin / "horizon-task").unlink()
    (Path(task["path"]) / ".env").write_text("TOKEN=keep-me\n")
    store._transaction(lambda c: c.execute("UPDATE coding_tasks SET status='creating' WHERE id=?", (task["id"],)))
    report = workspaces.reconcile()
    assert report["cleaned"] == [] and report["errors"]
    assert (Path(task["path"]) / ".env").read_text() == "TOKEN=keep-me\n"


def test_unknown_actions_from_another_workspace_do_not_block_resume(tmp_path, repo):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    repository = workspaces.register(repo)
    first, second = workspaces.create(repository["id"]), workspaces.create(repository["id"])
    conversation = store.create_conversation(mode="coding")["id"]
    run = ledger.start(conversation, "ollama", "m", "coding", "goal", {}, task_id=first["id"])["id"]
    ledger.begin_step(run, "tool", "apply_patch", None, {"fingerprint": "f"}, mutates=True)
    ledger.recover()
    child = ledger.start(conversation, "ollama", "m", "coding", "goal", {}, task_id=second["id"], parent_id=run)["id"]
    ledger.finish(child, "incomplete")
    assert ledger.uncertain_steps(child) == []
    assert len(ledger.uncertain_steps(run)) == 1


def test_reconcile_keeps_a_marked_creating_checkout_holding_ignored_files(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    (repo / ".gitignore").write_text(".env\n")
    git(repo, "add", ".gitignore")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "ignore")
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    (Path(task["path"]) / ".env").write_text("TOKEN=keep-me\n")  # Marker present, task never marked open.
    store._transaction(lambda c: c.execute("UPDATE coding_tasks SET status='creating' WHERE id=?", (task["id"],)))
    assert workspaces.reconcile()["cleaned"] == []
    assert (Path(task["path"]) / ".env").exists()


def test_export_redacts_credentials_and_resume_follows_the_profile(tmp_path):
    provider = ScriptedProvider(lambda *_: text("finished"))
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        ledger = app.state.ledger
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        assert client.put("/api/agents/reviewer", json={"instructions": "Review"}).status_code == 200
        from horizon.ade_api import run_config
        config = run_config({"agent": "reviewer"}, app.state.store)
        run = ledger.start(thread, "ollama", "test-model", "chat", "use OPENAI_API_KEY=sk-live-abcdefghijklmnop1234",
                           config)["id"]
        ledger.finish(run, "incomplete")
        exported = json.dumps(client.get(f"/api/runs/{run}/export").json())
        assert "abcdefghijklmnop1234" not in exported and "[redacted]" in exported
        client.put("/api/agents/reviewer", json={"instructions": "Review", "allow_writes": False})
        resumed = client.post(f"/api/runs/{run}/resume").json()["run"]["id"]
        assert ledger.inputs(resumed)["config"]["allow_writes"] is False
        from test_ade import finish
        finish(client, resumed)
        client.delete("/api/agents/reviewer")
        assert client.post(f"/api/runs/{resumed}/resume").status_code == 409
        assert client.get(f"/api/conversations/{thread}/runs").json()["total"] == 2


def test_export_tolerates_huge_numbers_and_cli_json_stays_valid_on_ascii_consoles(tmp_path, capsys, monkeypatch):
    import io, sys
    from horizon import cli
    provider = ScriptedProvider(lambda *_: text("finished"))
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        goal = json.dumps({"login": {"password": "hunter2-very-secret"}, "n": 0}).replace("0}", "9" * 5000 + "}")
        run = app.state.ledger.start(thread, "ollama", "test-model", "chat", goal, {})["id"]
        app.state.ledger.finish(run, "incomplete")
        response = client.get(f"/api/runs/{run}/export")
        assert response.status_code == 200 and "hunter2-very-secret" not in response.text
        assert response.json()["format"] == "horizon-run-export/1"
    ascii_out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", ascii_out)
    cli.output({"title": "release 😀"})
    ascii_out.seek(0)
    assert json.loads(ascii_out.buffer.getvalue().decode("ascii")) == {"title": "release 😀"}


def _age(task, days):
    admin = Path(horizon_git(task["path"], "rev-parse", "--path-format=absolute", "--git-dir").strip())
    stamp = admin / "horizon-decided"
    old = stamp.stat().st_mtime - days * 86400
    stamp.write_text(str(int(old)))


def test_cleanup_removes_only_old_decided_worktrees_and_keeps_data(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    (repo / ".gitignore").write_text(".private-note\n")
    git(repo, "add", ".gitignore")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "ignore")
    repository = workspaces.register(repo)["id"]

    def decided(decision, edit=None):
        task = workspaces.create(repository)
        if edit:
            edit(Path(task["path"]))
        digest = workspaces.review(task["id"])["digest"] if decision == "accepted" else None
        workspaces.decide(task["id"], decision, digest)
        _age(task, 30)
        return task
    clean = decided("discarded")
    edited = decided("discarded", lambda p: (p / "calc.py").write_text("changed\n"))
    ignored = decided("discarded", lambda p: (p / ".private-note").write_text("keep"))
    recent = workspaces.create(repository)
    workspaces.decide(recent["id"], "discarded")
    active = workspaces.create(repository)

    report = workspaces.cleanup(7)
    assert sorted(report["removed"]) == sorted([clean["id"], edited["id"]])
    assert report["archived"] == [edited["id"]]
    assert "changed" in (tmp_path / "isolated" / "archive" / f"{edited['id']}.patch").read_text()
    assert not Path(clean["path"]).exists() and not Path(edited["path"]).exists()
    assert (Path(ignored["path"]) / ".private-note").read_text() == "keep"
    assert [item["task_id"] for item in report["skipped"]] == [ignored["id"]]
    assert Path(recent["path"]).exists() and Path(active["path"]).exists()
    assert workspaces.task(active["id"])["status"] == "open"
    assert workspaces.cleanup(7)["removed"] == []
    with pytest.raises(ValueError):
        workspaces.cleanup(-1)


@pytest.mark.parametrize("name", [".env", "config/credentials.json", "private/notes.txt"])
def test_cleanup_keeps_a_worktree_whose_private_files_cannot_be_archived(tmp_path, repo, name):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    task = workspaces.create(workspaces.register(repo)["id"])
    private = Path(task["path"]) / name
    private.parent.mkdir(exist_ok=True)
    private.write_text("only copy", encoding="utf-8")
    workspaces.decide(task["id"], "discarded")
    _age(task, 30)

    report = workspaces.cleanup(7)
    assert report["removed"] == [] and report["archived"] == []
    assert report["skipped"] == [{"task_id": task["id"], "reason": "has private files the archive cannot hold"}]
    assert private.read_text(encoding="utf-8") == "only copy"


def test_cleanup_archives_raw_diff_bytes_and_checks_against_base(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    repository = workspaces.register(repo)["id"]
    task = workspaces.create(repository)
    worktree = Path(task["path"])
    (worktree / "calc.py").write_bytes(b"def add(a, b):\r\n    return a + b  # \xff\r\n")
    (worktree / "untracked.bin").write_bytes(b"untracked\x00\r\n\xff")
    workspaces.decide(task["id"], "discarded")
    _age(task, 30)

    report = workspaces.cleanup(7)
    archive = (tmp_path / "isolated" / "archive" / f"{task['id']}.patch").read_bytes()
    assert task["id"] in report["archived"] and task["id"] in report["removed"]
    assert b"\xff" in archive and b"\r\n" in archive
    assert b"diff --git a/untracked.bin b/untracked.bin" in archive
    assert not worktree.exists()


def test_cleanup_keeps_worktree_and_reports_archive_verification_failure(tmp_path, repo, monkeypatch):
    import horizon.coding as coding_module

    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "isolated")
    repository = workspaces.register(repo)["id"]
    task = workspaces.create(repository)
    worktree = Path(task["path"])
    (worktree / "calc.py").write_text("changed\n", encoding="utf-8")
    workspaces.decide(task["id"], "discarded")
    _age(task, 30)
    original_git = coding_module.git

    def fail_verification(path, *args, **kwargs):
        if args and args[0] == "apply":
            raise ValueError("archive verification failed")
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(coding_module, "git", fail_verification)
    report = workspaces.cleanup(7)
    assert task["id"] not in report["removed"]
    assert any(item["task_id"] == task["id"] and "archive verification failed" in item["error"]
               for item in report["errors"])
    assert worktree.exists()


def test_discard_requires_confirmation_over_api(tmp_path, repo):
    app = application(tmp_path, ScriptedProvider(lambda messages, turn: text("ok")))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        url = f"/api/coding/tasks/{task['id']}/decision"
        rejected = client.post(url, json={"decision": "discarded"})
        assert rejected.status_code == 400 and "confirm" in rejected.json()["detail"]
        assert client.post(url, json={"decision": "discarded", "confirm": "yes"}).status_code == 400
        assert client.get(f"/api/coding/tasks/{task['id']}").json()["task"]["status"] == "open"
        assert client.post(url, json={"decision": "discarded", "confirm": True}).status_code == 200
        assert client.post("/api/coding/cleanup", json={"days": 7}).json()["report"]["removed"] == []
        assert client.post("/api/coding/cleanup", json={"days": -1}).status_code == 422
