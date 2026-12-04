import asyncio
import shutil
import subprocess

import pytest

from horizon.ledger import Ledger
from horizon.providers import Provider
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.coding import Workspaces


class NoCallProvider(Provider):
    def __init__(self):
        super().__init__("ollama", model="fake")
        self.calls = 0

    async def complete(self, messages, tools=None):
        self.calls += 1
        return {"role": "assistant", "content": "unexpected provider call"}


class EmptyToolbox:
    def schemas(self):
        return []


def test_conflict_clarification_is_deterministic_and_incomplete(tmp_path):
    async def scenario():
        store = Store(tmp_path / "horizon.sqlite")
        conversation = store.create_conversation()["id"]
        store.add_memory("vim", scope="user", kind="preference", key="editor")
        store.add_memory("emacs", scope="user", kind="preference", key="editor")
        provider = NoCallProvider()
        runtime = Runtime(store, EmptyToolbox(), provider)

        run = runtime.start(conversation, "Which editor should I use?")
        await runtime.tasks[run["id"]]

        assert provider.calls == 0
        assert store.get_run(run["id"])["status"] == "incomplete"
        answer = store.messages(conversation)[-1]
        assert "editor" in answer["content"]
        event = [item for item in store.events(run["id"]) if item["kind"] == "message"][-1]
        assert event["data"]["id"] == answer["id"]
    asyncio.run(scenario())


def test_commitments_stay_open_until_resolved(tmp_path):
    store = Store(tmp_path / "horizon.sqlite")
    conversation = store.create_conversation()["id"]
    ledger = Ledger(store)
    item = ledger.add_commitment(conversation, "Keep the migration reversible")

    assert ledger.commitments(conversation, open_only=True) == [item]
    assert ledger.update_commitment(conversation, item["id"], status="completed")
    assert ledger.commitments(conversation, open_only=True) == []
    assert ledger.commitment(conversation, item["id"])["status"] == "completed"


def test_run_scoped_commitments_filter_and_memory_tool_use_run_inputs(tmp_path):
    async def scenario():
        store = Store(tmp_path / "horizon.sqlite")
        conversation = store.create_conversation()["id"]
        ledger = Ledger(store)
        run = ledger.start(conversation, "ollama", "fake", "chat", "Remember a preference", {})
        scoped = ledger.add_commitment(conversation, "Keep this promise", run_id=run["id"])
        general = ledger.add_commitment(conversation, "General promise")
        assert {item["id"] for item in ledger.commitments(conversation, run_id=run["id"])} == {
            scoped["id"], general["id"]}

        runtime = Runtime(store, EmptyToolbox(), NoCallProvider())
        await runtime._execute_tool("remember_memory", {
            "content": "Prefer concise answers", "kind": "preference", "key": "response-style"
        }, conversation, EmptyToolbox(), run_id=run["id"])
        memory = store.prompt_memories("concise answers")["memories"][0]
        assert memory["key"] == "response-style"
        assert memory["kind"] == "preference"
    asyncio.run(scenario())


@pytest.mark.skipif(not shutil.which("bwrap"), reason="Bubblewrap required for repository verification")
def test_automatic_verification_is_receipt_backed_cached_and_supersedes(tmp_path):
    probe = subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr",
                            "--symlink", "usr/lib64", "/lib64", "--", "/usr/bin/true"], capture_output=True)
    if probe.returncode:
        pytest.skip("Bubblewrap namespaces unavailable")

    async def scenario():
        source = tmp_path / "source"
        source.mkdir()
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
        (source / "README").write_text("fixture\n")
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "commit", "-qm", "fixture"], check=True)

        store = Store(tmp_path / "state.sqlite")
        ledger = Ledger(store)
        workspaces = Workspaces(store, tmp_path / "worktrees")
        repository = workspaces.register(source)
        task = workspaces.create(repository["id"])
        conversation = store.create_conversation()["id"]
        config = {"verification": ["/usr/bin/true"], "budgets": {"verification_seconds": 10}}
        run = ledger.start(conversation, "ollama", "fake", "coding", "check", config, task_id=task["id"])
        runtime = Runtime(store, EmptyToolbox(), NoCallProvider(), workspaces=workspaces)

        fact = await runtime._auto_repository_check(run["id"], task, config)
        assert fact["source"] == "repository_verification"
        receipt = next(step for step in ledger.steps(run["id"]) if step["name"] == "repository_verification_precheck")
        assert receipt["status"] == "succeeded"
        assert receipt["result"]["outcome"] == "passed"
        assert "stdout" not in receipt["result"] and "stderr" not in receipt["result"]
        assert fact["provenance"]["receipt_step_id"] == receipt["id"]

        assert await runtime._auto_repository_check(run["id"], task, config) == fact
        assert len(ledger.steps(run["id"])) == 1

        failing = {**config, "verification": ["/usr/bin/false"]}
        failed_fact = await runtime._auto_repository_check(run["id"], task, failing)
        failed_step = ledger.steps(run["id"])[-1]
        assert failed_step["status"] == "failed"
        assert failed_fact["provenance"]["outcome"] == "failed"
        assert store.verification_fact(repository["id"], failed_fact["provenance"]["command_id"], task["base"])["id"] == failed_fact["id"]

    asyncio.run(scenario())


def test_machine_verification_facts_reject_manual_superseding_and_keep_provenance(tmp_path):
    from datetime import datetime, timedelta, timezone

    store = Store(tmp_path / "state.sqlite")
    now = datetime.now(timezone.utc)
    stamp = lambda value: value.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    fact = store.record_verification_fact(content="passed", repository_id="repo", key="repository-verification:id",
        command_id="id", revision="revision", checked_at=stamp(now), expires_at=stamp(now + timedelta(hours=1)),
        receipt_step_id="receipt", passed=True)
    assert store.search_memories("passed", repository_id="repo")[0]["provenance"]["receipt_step_id"] == "receipt"
    with pytest.raises(ValueError, match="managed from verification receipts"):
        store.add_memory("forged", scope="project", repository_id="repo", kind="fact", key="other",
            checked_at=stamp(now), expires_at=stamp(now + timedelta(hours=1)), repo_revision="revision",
            supersedes_id=fact["id"])
