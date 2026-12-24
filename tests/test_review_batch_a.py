import asyncio
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from horizon.coding import CodingTools, Workspaces, git, worktree_digest
from horizon.ledger import Ledger, budgets_for, encode
from horizon.providers import Provider, ProviderError, ProviderRegistry
from horizon.run_policy import RunPolicy
from horizon.runtime import IncompleteRun, Runtime
from horizon.store import Store
from horizon.tools import Toolbox
from test_ade import ScriptedProvider, application, finish, text, use


@pytest.fixture
def repository(tmp_path):
    path = tmp_path / "source"
    path.mkdir()
    git(path, "init", "-q")
    (path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git(path, "add", "calc.py")
    git(path, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "initial")
    return path


def _task_context(tmp_path, repository):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "workspaces")
    task = workspaces.create(workspaces.register(repository)["id"])
    return store, ledger, workspaces, task


def test_a1_verification_receipt_is_stale_after_out_of_band_worktree_edit(tmp_path, repository):
    store, ledger, _workspaces, task = _task_context(tmp_path, repository)
    conversation = store.create_conversation(mode="coding")["id"]
    command = ["/usr/bin/true"]
    run = ledger.start(conversation, "ollama", "m", "coding", "verify the change",
                       {"verification": command}, task_id=task["id"])["id"]
    ledger.set_plan(run, [{"description": "The check passes", "check": command}])
    criterion = ledger.criteria(run)[0]["id"]
    step = ledger.begin_step(run, "tool", "run_verification", None,
                             {"criteria": [criterion], "command": command})
    digest = worktree_digest(task["path"])
    ledger.finish_step(step, "succeeded", {"returncode": 0, "worktree_digest": digest,
                                             "workspace_stable": True})
    assert ledger.check(run, criterion, step, "exit zero")["verified"] == criterion
    assert ledger.criteria(run)[0]["status"] == "verified"

    (Path(task["path"]) / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8")
    assert "error" in ledger.check(run, criterion, step, "old result")
    assert ledger.criteria(run)[0]["status"] == "stale"
    assert ledger.coverage(run)["criteria"][0]["status"] == "stale"


def test_a13_ignored_files_do_not_change_digest_or_stale_verified_criteria(tmp_path, repository):
    store, ledger, _workspaces, task = _task_context(tmp_path, repository)
    workspace = Path(task["path"])
    (workspace / ".gitignore").write_text(".cache/\n", encoding="utf-8")
    conversation = store.create_conversation(mode="coding")["id"]
    command = ["/usr/bin/true"]
    run = ledger.start(conversation, "ollama", "m", "coding", "verify the change",
                       {"verification": command}, task_id=task["id"])["id"]
    ledger.set_plan(run, [{"description": "The check passes", "check": command}])
    criterion = ledger.criteria(run)[0]["id"]
    step = ledger.begin_step(run, "tool", "run_verification", None,
                             {"criteria": [criterion], "command": command})
    before = worktree_digest(workspace)
    ledger.finish_step(step, "succeeded", {"returncode": 0, "worktree_digest": before,
                                             "workspace_stable": True})
    assert ledger.check(run, criterion, step, "exit zero")["verified"] == criterion

    ignored = workspace / ".cache" / "generated.pyc"
    ignored.parent.mkdir()
    ignored.write_bytes(b"ignored cache content")
    assert worktree_digest(workspace) == before
    assert ledger.criteria(run)[0]["status"] == "verified"


def test_a14_untracked_nonignored_file_changes_worktree_digest(tmp_path, repository):
    _store, _ledger, _workspaces, task = _task_context(tmp_path, repository)
    workspace = Path(task["path"])
    before = worktree_digest(workspace)
    new_file = workspace / "new.txt"
    new_file.write_text("Git-visible untracked content", encoding="utf-8")
    after_write = worktree_digest(workspace)
    assert after_write != before
    new_file.chmod(0o755)
    assert worktree_digest(workspace) != after_write


def test_a15_fifo_does_not_break_worktree_digest(tmp_path, repository):
    _store, _ledger, _workspaces, task = _task_context(tmp_path, repository)
    workspace = Path(task["path"])
    before = worktree_digest(workspace)
    os.mkfifo(workspace / "pipe")
    assert worktree_digest(workspace) == before


def test_a16_criteria_api_digest_work_runs_outside_the_event_loop(tmp_path, repository, monkeypatch):
    from test_ade import application, text

    app = application(tmp_path, ScriptedProvider(lambda *_: text()))
    store, ledger, workspaces = app.state.store, app.state.ledger, app.state.workspaces
    task = workspaces.create(workspaces.register(repository)["id"])
    conversation = store.create_conversation(mode="coding")["id"]
    command = ["/usr/bin/true"]
    run = ledger.start(conversation, "ollama", "m", "coding", "verify the change",
                       {"verification": command}, task_id=task["id"])["id"]
    ledger.set_plan(run, [{"description": "The check passes", "check": command}])
    criterion = ledger.criteria(run)[0]["id"]
    step = ledger.begin_step(run, "tool", "run_verification", None,
                             {"criteria": [criterion], "command": command})
    digest = worktree_digest(task["path"])
    ledger.finish_step(step, "succeeded", {"returncode": 0, "worktree_digest": digest,
                                             "workspace_stable": True})
    assert ledger.check(run, criterion, step, "exit zero")["verified"] == criterion

    import horizon.ledger as ledger_module

    original_digest = ledger_module.worktree_digest
    digest_threads = []

    def slow_digest(path):
        digest_threads.append(threading.get_ident())
        time.sleep(0.1)
        return original_digest(path)

    monkeypatch.setattr(ledger_module, "worktree_digest", slow_digest)

    async def check_endpoints():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1") as client:
            loop_thread = threading.get_ident()
            paths = (f"/api/runs/{run}", f"/api/conversations/{conversation}/runs",
                     f"/api/runs/{run}/coverage")
            for path in paths:
                request = asyncio.create_task(client.get(path))
                await asyncio.sleep(0.02)
                assert not request.done(), f"{path} blocked the event loop while hashing"
                response = await request
                assert response.status_code == 200, response.text
            assert len(digest_threads) == len(paths)  # Run detail reads its checklist once, also for coverage.
            assert all(thread_id != loop_thread for thread_id in digest_threads)

    asyncio.run(check_endpoints())


def test_a2_resume_does_not_reuse_edit_receipt_after_later_same_path_edit(tmp_path):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    parent = ledger.start(conversation, "ollama", "m", "chat", "edit", {})["id"]
    first_args = {"path": "note.txt", "before": "A", "after": "B"}
    first_fingerprint = hashlib.sha256(encode(dict(sorted(first_args.items()))).encode()).hexdigest()
    first = ledger.begin_step(parent, "tool", "replace_text", None,
                              {"path": "note.txt", "fingerprint": first_fingerprint}, mutates=True)
    ledger.finish_step(first, "succeeded", {"path": "note.txt"})
    later = ledger.begin_step(parent, "tool", "replace_text", None,
                              {"path": "note.txt", "fingerprint": "different-edit"}, mutates=True)
    ledger.finish_step(later, "succeeded", {"path": "note.txt"})
    ledger.finish(parent, "incomplete")
    child = ledger.start(conversation, "ollama", "m", "chat", "edit", {}, parent_id=parent)["id"]

    class CountingTools(Toolbox):
        def __init__(self, workspace):
            super().__init__(workspace)
            self.calls = []

        async def execute(self, name, arguments):
            self.calls.append((name, arguments))
            return {"path": arguments["path"]}

    tools = CountingTools(tmp_path)
    runtime = Runtime(store, tools, ScriptedProvider(lambda *_: text()), auto_memory=False)
    result = asyncio.run(runtime._tool(child, "replace_text", first_args, conversation, None, tools))
    assert len(tools.calls) == 1
    assert result.get("recovered") is not True


def test_a3_budget_summaries_and_provider_errors_are_redacted_before_persistence(tmp_path):
    secret = "sk-proj-123456789012345678901234"

    class SummaryProvider:
        provider_id = "ollama"
        model = "m"

        async def complete(self, messages, tools=None):
            return use("list_files", path=".") if tools is not None else text(f"OPENAI_API_KEY={secret}")

    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    budgets = budgets_for("chat", {"tool_calls": 1})
    config = {"budgets": budgets, "run_budget_caps": dict(budgets)}
    run = ledger.start(conversation, "ollama", "m", "chat", "summarize", config)["id"]
    runtime = Runtime(store, Toolbox(tmp_path), SummaryProvider(), auto_memory=False)
    asyncio.run(runtime._agent_loop(run, conversation, runtime.provider, [{"role": "user", "content": "go"}],
                                    agent=None, writable=True, max_calls=1,
                                    config={**config, "_policy": RunPolicy.for_run("chat", None, config)},
                                    toolbox=runtime.toolbox))
    persisted = json.dumps({"messages": store.messages(conversation), "events": store.events(run)})
    assert secret not in persisted
    assert "[redacted]" in persisted
    ledger.finish(run, "completed")

    class FailingProvider:
        provider_id = "ollama"
        model = "m"

        async def complete(self, *_args, **_kwargs):
            raise ProviderError(f"Ollama error: api_key={secret}")

    failed_run = ledger.start(conversation, "ollama", "m", "chat", "fail", config)["id"]
    failing = Runtime(store, Toolbox(tmp_path), FailingProvider(), auto_memory=False)
    with pytest.raises(ProviderError):
        asyncio.run(failing._complete(failed_run, failing.provider, [], None, config, "act"))
    saved = json.dumps({"run": store.get_run(failed_run), "steps": ledger.steps(failed_run),
                        "events": store.events(failed_run)})
    assert secret not in saved
    assert "[redacted]" in saved

    ollama_conversation = store.create_conversation()["id"]
    ollama_run = ledger.start(ollama_conversation, "ollama", "m", "chat", "stream error", config)["id"]
    stream_provider = Provider("ollama", env={}, transport=httpx.MockTransport(lambda _request: httpx.Response(
        200, content=(json.dumps({"error": f"api_key={secret}"}) + "\n").encode())))
    stream_runtime = Runtime(store, Toolbox(tmp_path), stream_provider, auto_memory=False)
    with pytest.raises(ProviderError):
        asyncio.run(stream_runtime._complete(ollama_run, stream_provider, [], None, config, "act"))
    stream_saved = json.dumps({"steps": ledger.steps(ollama_run), "events": store.events(ollama_run)})
    assert secret not in stream_saved and "[redacted]" in stream_saved


def test_a4_workspace_latest_run_can_resume_after_a_newer_run_on_another_workspace(tmp_path, repository):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    workspaces = Workspaces(store, tmp_path / "workspaces")
    registered = workspaces.register(repository)["id"]
    task_a, task_b = workspaces.create(registered), workspaces.create(registered)
    conversation = store.create_conversation(mode="coding")["id"]
    config = {"budgets": budgets_for("coding", {})}
    first = ledger.start(conversation, "ollama", "m", "coding", "same goal", config,
                         task_id=task_a["id"])["id"]
    ledger.finish(first, "incomplete")
    other = ledger.start(conversation, "ollama", "m", "coding", "other workspace", config,
                         task_id=task_b["id"], parent_id=first)["id"]
    ledger.finish(other, "incomplete")
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text("done")),
                      workspaces=workspaces, auto_memory=False)

    async def resume_and_wait():
        resumed = runtime.resume(first)
        await asyncio.gather(runtime.tasks[resumed["id"]], return_exceptions=True)
        return resumed

    resumed = asyncio.run(resume_and_wait())
    assert ledger.inputs(resumed["id"])["parent_id"] == first
    assert ledger.inputs(resumed["id"])["task_id"] == task_a["id"]


def test_a5_failed_command_that_changed_worktree_needs_reconciliation(tmp_path, repository):
    store, ledger, _workspaces, task = _task_context(tmp_path, repository)
    conversation = store.create_conversation(mode="coding")["id"]
    config = {"budgets": budgets_for("coding", {})}
    run = ledger.start(conversation, "ollama", "m", "coding", "run a command", config,
                       task_id=task["id"])["id"]

    class TerminalCodingTools(CodingTools):
        async def execute(self, name, arguments):
            if name == "run_command":
                return await self._run_command(arguments["argv"])
            return await super().execute(name, arguments)

    tools = TerminalCodingTools(task["path"], None)
    runtime = Runtime(store, tools, ScriptedProvider(lambda *_: text()), workspaces=_workspaces,
                      auto_memory=False)
    settled = asyncio.run(runtime._tool(run, "run_command", {
        "argv": [sys.executable, "-c", "raise SystemExit(3)"]}, conversation, None, tools))
    first_step = next(item for item in ledger.steps(run) if item["id"] == settled["step_id"])
    assert first_step["status"] == "failed"

    changed = asyncio.run(runtime._tool(run, "run_command", {
        "argv": [sys.executable, "-c", "from pathlib import Path; Path('calc.py').write_text('partial'); raise SystemExit(3)"]},
        conversation, None, tools))
    second_step = next(item for item in ledger.steps(run) if item["id"] == changed["step_id"])
    assert second_step["status"] == "unknown"
    assert ledger.uncertain_steps(run)[0]["step_id"] == changed["step_id"]


def test_a6_new_continuation_goal_is_saved_atomically_as_a_user_message(tmp_path):
    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    conversation = store.create_conversation()["id"]
    parent = ledger.start(conversation, "ollama", "m", "chat", "original goal", {})["id"]
    ledger.finish(parent, "incomplete")
    child = ledger.start(conversation, "ollama", "m", "chat", "new review instruction", {},
                         parent_id=parent)["id"]
    messages = store.messages(conversation)
    assert [item["content"] for item in messages if item["role"] == "user"] == [
        "original goal", "new review instruction"]
    assert ledger.inputs(child)["goal"] == "new review instruction"


def test_a7_member_tool_limits_are_bounded_by_run_cap_and_independent_per_member(tmp_path):
    class ToolingProvider:
        provider_id = "ollama"
        model = "m"

        async def complete(self, _messages, tools=None):
            return use("list_files", path=".") if tools is not None else text("summary")

    store = Store(tmp_path / "ledger.sqlite")
    ledger = Ledger(store)
    provider = ToolingProvider()
    toolbox = Toolbox(tmp_path)
    runtime = Runtime(store, toolbox, provider, auto_memory=False)
    profiles = [{"name": name, "config": {"budgets": {"tool_calls": member_limit}}}
                for name, member_limit in (("one", 2), ("two", 2))]

    async def exercise(run_limit, member_profiles):
        conversation = store.create_conversation()["id"]
        budgets = budgets_for("chat", {"tool_calls": run_limit})
        config = {"budgets": budgets, "run_budget_caps": dict(budgets), "member_fallback": {
            "provider": "ollama", "model": "m"}, "agent_profiles": member_profiles}
        run = ledger.start(conversation, "ollama", "m", "chat", "Discuss", config)["id"]
        try:
            await runtime._run_profile_group(run, conversation, "Discuss", provider,
                                             {**config, "_policy": RunPolicy.for_run("chat", None, config)})
        except IncompleteRun:
            pass  # A refused call at the run-wide limit correctly makes the group incomplete.
        started = [event for event in store.events(run) if event["kind"] == "tool_started"]
        ledger.finish(run, "incomplete")
        return len(started)

    assert asyncio.run(exercise(1, profiles)) == 1
    low_members = [{"name": name, "config": {"budgets": {"tool_calls": 1}}}
                   for name in ("one", "two")]
    assert asyncio.run(exercise(4, low_members)) == 2


def test_a8_unset_group_member_stays_on_workspace_default_after_newer_planning_run(tmp_path):
    provider = ScriptedProvider(lambda *_: text("group result"))
    from fastapi.testclient import TestClient

    app = application(tmp_path, provider)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.put("/api/agents/openai_member", json={
            "provider": "openai", "model": "member-model"}).status_code == 200
        assert client.put("/api/agents/default_member", json={}).status_code == 200
        app.state.store._transaction(lambda conn: conn.execute(
            "INSERT INTO app_preferences VALUES ('model',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ('{"provider":"ollama","model":"global-model"}',)))
        conversation = client.post("/api/conversations", json={
            "agents": ["openai_member", "default_member"]}).json()["conversation"]
        for _ in range(2):
            response = client.post(f"/api/conversations/{conversation['id']}/runs", json={
                "content": "Discuss", "criteria": ["Discuss"]})
            assert response.status_code == 200, response.text
            finish(client, response.json()["run"]["id"])
    assert provider.resolutions.count(("ollama", "global-model")) == 2


class _DripStream(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload

    async def __aiter__(self):
        for offset in range(0, len(self.payload), 8):
            await asyncio.sleep(0.35)
            yield self.payload[offset:offset + 8]

    async def aclose(self):
        return None


def test_a9_model_discovery_has_a_total_deadline_even_when_response_keeps_progressing():
    payload = json.dumps({"data": [{"id": "m"}]}).encode()
    provider = Provider("openai", env={"OPENAI_COMPATIBLE_ENDPOINT": "http://local/v1",
                                        "OPENAI_COMPATIBLE_MODEL": "m"}, timeout=1,
                        transport=httpx.MockTransport(lambda _request: httpx.Response(
                            200, stream=_DripStream(payload))))
    started = time.monotonic()
    assert asyncio.run(provider.discover_models()) == []
    assert time.monotonic() - started < 2.0


def test_a10_prompt_freshness_git_checks_run_off_the_event_loop(tmp_path, repository, monkeypatch):
    import horizon.runtime_verification as runtime_module

    store, ledger, workspaces, task = _task_context(tmp_path, repository)
    conversation = store.create_conversation(mode="coding")["id"]
    budgets = budgets_for("coding", {})
    run = ledger.start(conversation, "ollama", "m", "coding", "inspect", {"budgets": budgets},
                       task_id=task["id"])["id"]
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()),
                      workspaces=workspaces, auto_memory=False)
    main_thread = threading.get_ident()
    calls = []
    original_git = runtime_module.git

    def tracked_git(*args, **kwargs):
        calls.append(threading.get_ident())
        return original_git(*args, **kwargs)

    monkeypatch.setattr(runtime_module, "git", tracked_git)
    config = {"budgets": budgets, "_policy": RunPolicy.for_run("coding", task["id"], {"budgets": budgets}),
              "_verification_memory": [{"id": "m1", "key": "k", "kind": "note", "content": "fact"}]}
    asyncio.run(runtime._context(run, [{"role": "user", "content": "inspect"}], config))
    assert len(calls) == 3 and all(thread_id != main_thread for thread_id in calls)


def test_a11_full_openai_completion_endpoint_discovers_models_from_api_base():
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    provider = Provider("openai", env={"OPENAI_COMPATIBLE_ENDPOINT": "http://local/v1/chat/completions",
                                        "OPENAI_COMPATIBLE_MODEL": "m"},
                        transport=httpx.MockTransport(handler))
    assert asyncio.run(provider.discover_models()) == ["m"]
    assert asyncio.run(provider.complete([{"role": "user", "content": "hello"}]))["content"] == "ok"
    assert paths == ["/v1/models", "/v1/chat/completions"]


def test_a12_diagnostic_provider_profiles_strip_endpoint_credentials_and_query(tmp_path):
    registry = ProviderRegistry({
        "HORIZON_PROVIDER": "openai",
        "OPENAI_COMPATIBLE_ENDPOINT": "https://alice:password123@example.test/v1?token=query-secret#fragment-secret",
        "OPENAI_COMPATIBLE_MODEL": "m",
        "OLLAMA_ENDPOINT": "http://user:pass@localhost:11434/api?key=ollama-secret#frag",
    })
    values = [registry.get_profile("openai"), registry.get_config("openai"), registry.get_config("ollama")]
    encoded = json.dumps(values)
    for secret in ("alice", "password123", "query-secret", "fragment-secret", "ollama-secret", "user:pass"):
        assert secret not in encoded
    assert values[0]["endpoint"] == "https://example.test/v1"
    assert registry.get_profile("ollama")["endpoint"] == "http://localhost:11434/api"


def test_a17_worktree_digest_git_failure_is_an_oserror(tmp_path, monkeypatch):
    import subprocess
    import pytest
    import horizon.coding as coding

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(["git"], 20)

    monkeypatch.setattr(coding, "git", boom)
    with pytest.raises(OSError):
        coding.worktree_digest(tmp_path)
