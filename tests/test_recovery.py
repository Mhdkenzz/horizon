import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from horizon.coding import ENV, Workspaces, git as horizon_git
from horizon.ledger import Ledger
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox

from test_ade import ScriptedProvider, application, text


def git(repository, *args):
    return subprocess.check_output(["git", "-C", str(repository), *args], env=ENV, text=True).strip()


@pytest.fixture
def repo(tmp_path):
    repository = tmp_path / "repo"
    repository.mkdir()
    git(repository, "init", "-q")
    (repository / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    git(repository, "add", "calc.py")
    git(repository, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "initial")
    return repository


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
        ledger, store = app.state.ledger, app.state.store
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


def test_reconcile_removes_orphans_cleans_closed_tasks_and_flags_missing(tmp_path, repo):
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    root = tmp_path / "isolated"
    workspaces = Workspaces(store, root)
    repository = workspaces.register(repo)
    vanished = workspaces.create(repository["id"])
    accepted = workspaces.create(repository["id"])
    horizon_git(repo, "worktree", "remove", "--force", vanished["path"])
    # Simulate a crash after the task was closed but before its worktree was removed.
    store._transaction(lambda c: c.execute("UPDATE coding_tasks SET status='discarded' WHERE id=?",
                                           (accepted["id"],)))
    # Simulate a crash between `git worktree add` and the task insert.
    orphan = root / "orphan-task"
    horizon_git(repo, "worktree", "add", "--detach", str(orphan), "HEAD")
    stranger = root / "not-a-worktree"
    stranger.mkdir()
    (stranger / "keep.txt").write_text("mine")

    report = workspaces.reconcile()

    assert report["missing"] == [vanished["id"]]
    assert workspaces.task(vanished["id"])["status"] == "missing"
    assert report["cleaned"] == [accepted["id"]] and not Path(accepted["path"]).exists()
    assert report["orphans_removed"] == ["orphan-task"] and not orphan.exists()
    assert report["left_alone"] == ["not-a-worktree"] and (stranger / "keep.txt").read_text() == "mine"
    assert str(orphan) not in git(repo, "worktree", "list")
    assert "a - b" in (repo / "calc.py").read_text()
    assert workspaces.reconcile() == {"cleaned": [], "missing": [], "orphans_removed": [],
                                      "left_alone": ["not-a-worktree"], "errors": []}


def test_reconcile_leaves_worktrees_of_unregistered_repositories(tmp_path, repo):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    (other / "x").write_text("x")
    git(other, "add", "x")
    git(other, "-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-qm", "x")
    store = Store(tmp_path / "tasks.sqlite")
    Ledger(store)
    root = tmp_path / "isolated"
    workspaces = Workspaces(store, root)
    workspaces.register(repo)
    root.mkdir()
    foreign = root / "foreign"
    horizon_git(other, "worktree", "add", "--detach", str(foreign), "HEAD")
    assert workspaces.reconcile()["left_alone"] == ["foreign"]
    assert foreign.exists()


def test_closed_or_missing_workspace_cannot_start_a_coding_run(tmp_path, repo):
    provider = ScriptedProvider(lambda *_: text())
    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        assert client.post(f"/api/coding/tasks/{task['id']}/decision", json={"decision": "discarded"}).status_code == 200
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Fix it.", "mode": "coding", "task_id": task["id"], "criteria": ["Fixed"]})
        assert response.status_code in (409, 422) and "discarded" in response.text
