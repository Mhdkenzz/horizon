import asyncio
import json

from horizon.ade_api import run_config
from horizon.ledger import Ledger
from horizon.profiles import ModelProfile
from horizon.providers import Provider
from horizon.runtime import Runtime
from horizon.store import Store, skill_hash
from horizon.tools import Toolbox


class SessionProvider(Provider):
    provider_id = "test"
    model = "test"

    def __init__(self, respond=None, profile=None):
        self.respond = respond
        self.profile = profile
        self.requests = []

    async def complete(self, messages, tools=None, model=None):
        prompt = "\n".join(item["content"] for item in messages if item["role"] == "developer")
        self.requests.append((prompt, {item["function"]["name"] for item in tools or []}))
        if self.respond:
            return self.respond(len(self.requests), messages)
        return {"role": "assistant", "content": "Done."}


def _activate(store, title, instructions="Private procedure text", *, description=None):
    skill = store.create_skill(title, description or f"How to do {title}", instructions)
    store.set_skill_gate(skill["id"], "active", {"decision": "activated", "skill_hash": skill_hash(skill)})
    return skill["id"]


def _run_session(store, workspace, conversation, *, mode="chat", config=None, provider=None, parent_id=None):
    provider = provider or SessionProvider()

    async def turn():
        runtime = Runtime(store, Toolbox(workspace), provider, auto_memory=False)
        run_id = runtime.start(conversation, "Discuss the request.", mode=mode, config=config, parent_id=parent_id)["id"]
        await runtime.tasks[run_id]
        await runtime.close()
        saved = store.get_run(run_id)
        assert saved and saved["status"] == "completed", saved

    asyncio.run(turn())
    return provider.requests


def _load_skill(**arguments):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": "load_skill", "arguments": json.dumps(arguments)}}]}


def _tool_reply(messages):
    return json.loads(next(item["content"] for item in reversed(messages) if item["role"] == "tool"))


def test_conversation_keeps_initial_documents_and_skill_index_after_restart(tmp_path):
    owner = tmp_path / "owner"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = Store(owner / "state.sqlite")
    conversation = store.create_conversation()["id"]
    documents = {"SOUL": owner, "MEMORY": owner, "USER": owner, "AGENTS": workspace}
    for name, directory in documents.items():
        (directory / f"{name}.md").write_text(f"{name} ORIGINAL")
    (workspace / "SOUL.md").write_text("WORKSPACE SOUL SHADOW")
    _activate(store, "Original skill")

    first, = _run_session(store, workspace, conversation)
    for name, directory in documents.items():
        (directory / f"{name}.md").write_text(f"{name} UPDATED")

    reopened = Store(owner / "state.sqlite")
    _activate(reopened, "Later skill")
    second, = _run_session(reopened, workspace, conversation, config={"allow_writes": False})
    new, = _run_session(reopened, workspace, reopened.create_conversation()["id"])
    for prompt, tools in (first, second):
        assert "load_skill" in tools and "Original skill" in prompt and "Later skill" not in prompt
        assert all(f"{name} ORIGINAL" in prompt for name in documents)
        assert "WORKSPACE SOUL SHADOW" not in prompt
        assert "UPDATED" not in prompt
        assert "Private procedure text" not in prompt
    assert "write_file" not in second[1]
    assert all(f"{name} UPDATED" in new[0] for name in documents)
    assert "Later skill" in new[0]


def test_read_only_group_uses_the_same_frozen_documents_and_skill_index(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = Store(tmp_path / "state" / "db.sqlite")
    (tmp_path / "state" / "USER.md").write_text("FROZEN USER REFERENCE")
    conversation = store.create_conversation()["id"]
    _activate(store, "Shared frozen skill")
    _run_session(store, workspace, conversation)
    _activate(store, "Newly enabled skill")
    members = [{"name": name, "config": {}} for name in ("alpha", "beta")]
    requests = _run_session(store, workspace, conversation, mode="agent_room", config={"agent_profiles": members})
    assert len(requests) == 2
    for prompt, tools in requests:
        assert "Shared frozen skill" in prompt and "Newly enabled skill" not in prompt
        assert "FROZEN USER REFERENCE" in prompt
        assert "load_skill" in tools and "write_file" not in tools


def test_group_member_cannot_expand_request_tool_allowlist(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite")
    config = {"tools_allow": ["read_file"], "agent_profiles": [
        {"name": "alpha", "config": {"tools_allow": ["read_file", "load_skill"]}},
        {"name": "beta", "config": {}}]}
    requests = _run_session(store, tmp_path, store.create_conversation()["id"], mode="agent_room", config=config)
    assert len(requests) == 2
    assert all(names == {"read_file"} and "skill index" not in prompt for prompt, names in requests)


def test_hidden_skill_tool_is_not_advertised_and_cannot_be_called(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill = _activate(store, "Hidden skill")

    def respond(turn, messages):
        if turn == 1:
            return _load_skill(skill_id=skill)
        assert "not exposed" in _tool_reply(messages)["error"]
        return {"role": "assistant", "content": "Done."}

    for config, profile in [(run_config({"tools_allow": ["read_file"]}, store), None),
                            (run_config({"tools_allow": ["load_skill", "read_file"]}, store),
                             ModelProfile("restricted", tools_allow=("read_file",)))]:
        conversation = store.create_conversation()["id"]
        requests = _run_session(store, workspace, conversation, config=config, provider=SessionProvider(respond, profile))
        assert all(names == {"read_file"} for _, names in requests)
        assert all("Hidden skill" not in prompt and "load_skill" not in prompt for prompt, _ in requests)


def test_frozen_skill_directory_pages_on_demand_and_enforces_current_revocations(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ids = [_activate(store, f"Directory skill {i:02}") for i in range(16)]
    conversation = store.create_conversation()["id"]
    _run_session(store, workspace, conversation)
    revoked, denied = ids[:2]
    store.update_skill(revoked, status="paused")
    newly_active = _activate(store, "Not part of this conversation")
    seen = []

    def respond(turn, messages):
        if turn == 1:
            return _load_skill(offset=0)
        if turn in {2, 3, 4}:
            page = _tool_reply(messages)
            seen.extend(item["id"] for item in page["skills"])
            assert 0 < len(page["skills"]) <= 8
            assert "Private procedure text" not in json.dumps(page)
            if page["next_offset"] is not None:
                return _load_skill(offset=page["next_offset"])
            return _load_skill(skill_id=denied)
        assert "unavailable" in _tool_reply(messages)["error"].lower()
        return {"role": "assistant", "content": "Done."}

    config = run_config({"skills_deny": [denied], "budgets": {"tool_calls": 8}}, store)
    requests = _run_session(store, workspace, conversation, config=config, provider=SessionProvider(respond))
    first_prompt = requests[0][0]
    assert sum(f"Directory skill {i:02}" in first_prompt for i in range(16)) < len(ids) - 2
    assert "next_offset" in first_prompt and "load_skill" in first_prompt
    assert {revoked, denied, newly_active}.isdisjoint(seen)
    assert len(seen) == len(set(seen))
    assert set(seen) == set(ids[2:]) | {"horizon-cli", "blocker-recovery"}


def test_long_skill_metadata_pages_remain_structured(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite")
    ids = {_activate(store, f"Verbose skill {i}: " + '\\' * 130, description='"' * 400) for i in range(7)}

    def respond(turn, messages):
        if turn == 1:
            return _load_skill(offset=2)
        page = _tool_reply(messages)
        assert len(page["skills"]) == 6
        assert {skill["id"] for skill in page["skills"]} <= ids
        assert page["next_offset"] is not None and "artifact" not in page
        return {"role": "assistant", "content": "Done."}

    _run_session(store, tmp_path, store.create_conversation()["id"], provider=SessionProvider(respond))


def test_skill_revoked_after_discovery_cannot_be_loaded_in_the_same_turn(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = Store(tmp_path / "state" / "db.sqlite")
    skill = _activate(store, "Revoked mid-run")

    def respond(turn, messages):
        if turn == 1:
            store.update_skill(skill, status="paused")
            return _load_skill(skill_id=skill)
        assert "unavailable" in _tool_reply(messages)["error"].lower()
        return {"role": "assistant", "content": "Done."}

    requests = _run_session(store, workspace, store.create_conversation()["id"], provider=SessionProvider(respond))
    assert "Revoked mid-run" in requests[0][0] and "Revoked mid-run" not in requests[1][0]


def test_previously_loaded_skill_instructions_are_not_replayed_after_revocation(tmp_path):
    database = tmp_path / "state" / "db.sqlite"
    store = Store(database)
    skill = _activate(store, "Revocable procedure", "SENSITIVE PROCEDURE SENTINEL")
    conversation = store.create_conversation()["id"]

    def load(turn, messages):
        if turn == 1:
            return _load_skill(skill_id=skill)
        assert _tool_reply(messages)["text"] == "SENSITIVE PROCEDURE SENTINEL"
        return {"role": "assistant", "content": "Loaded."}

    _run_session(store, tmp_path, conversation, provider=SessionProvider(load))
    store.update_skill(skill, status="paused")

    def inspect(_turn, messages):
        assert not any("SENSITIVE PROCEDURE SENTINEL" in message.get("content", "") for message in messages)
        return {"role": "assistant", "content": "Done."}

    prompt, = _run_session(Store(database), tmp_path, conversation, provider=SessionProvider(inspect))
    assert "Revocable procedure" not in prompt[0]


def test_legacy_skill_artifacts_cannot_bypass_skill_revocation(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite")
    conversation = store.create_conversation()["id"]
    skill = _activate(store, "Previously loaded")
    ledger = Ledger(store)
    parent = ledger.start(conversation, "test", "test", "chat", "Original request", {})["id"]
    step = ledger.begin_step(parent, "tool", "load_skill", None, {"skill_id": skill})
    ledger.finish_step(step, "succeeded", {"artifact": True}, artifact={"text": "REVOKED PROCEDURE"})
    ledger.finish(parent, "completed")
    store.update_skill(skill, status="paused")

    def respond(turn, messages):
        if turn == 1:
            return {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "read_artifact",
                "arguments": json.dumps({"step_id": step})}}]}
        assert "REVOKED PROCEDURE" not in json.dumps(_tool_reply(messages))
        assert "No artifact" in _tool_reply(messages)["error"]
        return {"role": "assistant", "content": "Done."}

    _run_session(store, tmp_path, conversation, provider=SessionProvider(respond), parent_id=parent)


def test_workspace_file_tool_cannot_change_owner_soul(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    soul = tmp_path / "SOUL.md"
    soul.write_text("Owner words")

    def respond(turn, messages):
        if turn == 1:
            return {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "write_file",
                "arguments": json.dumps({"path": "SOUL.md", "content": "Unauthorized change"})}}]}
        assert "error" in _tool_reply(messages)
        return {"role": "assistant", "content": "Done."}

    _run_session(store, tmp_path, store.create_conversation()["id"], provider=SessionProvider(respond))
    assert soul.read_text() == "Owner words"


def test_past_chat_search_tool_requires_explicit_current_turn_authorization():
    import pytest
    from horizon.session_context import past_chat_scope

    assert past_chat_scope({}) == "conversation"
    assert past_chat_scope({"scope": "user"}) == "user"
    for request in (None, "Search my past chats", {"scope": "room"}, {"owner": True}):
        with pytest.raises(ValueError):
            past_chat_scope(request)


def test_context_compression_summarizes_dropped_middle_turns_and_keeps_recent_and_status():
    from horizon.runtime import _bound_protocol_messages
    from horizon.runtime_prompt import SYSTEM_PROMPT

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for index in range(6):
        messages.extend([{"role": "user", "content": f"TURN-{index} " + "u" * 500},
                         {"role": "assistant", "content": f"ANSWER-{index} " + "a" * 500}])
    bounded = _bound_protocol_messages(messages, budget=2600,
                                       status="Horizon saved checklist: [{\"id\":\"verified\"}]\nReceipt: step-1")
    serialized = "\n".join(message.get("content", "") for message in bounded)

    assert "TURN-0" in serialized or "TURN-1" in serialized or "TURN-2" in serialized
    assert "TURN-5" in serialized and "ANSWER-5" in serialized
    assert "step-1" in serialized
    assert any("summary of omitted" in message.get("content", "").lower()
               for message in bounded if message.get("role") == "developer")


def test_session_status_is_separate_from_the_stable_system_prompt():
    from horizon.runtime import _bound_protocol_messages
    from horizon.runtime_prompt import SYSTEM_PROMPT

    messages = _bound_protocol_messages([{"role": "system", "content": SYSTEM_PROMPT}],
                                       status="Horizon saved checklist: []\nRecent action receipts: []")

    assert messages[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert messages[1]["role"] == "developer"
    assert "Horizon saved checklist" in messages[1]["content"]


def test_session_documents_are_capped_and_copied_as_a_fixed_snapshot(tmp_path):
    from horizon.session_context import read_session_documents

    (tmp_path / "MEMORY.md").write_text("m" * 3000)
    (tmp_path / "USER.md").write_text("Kenz prefers concise answers.")
    (tmp_path / "SOUL.md").write_text("Be direct.")
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("Project guidance.")

    snapshot = read_session_documents(tmp_path, project, owner_root=tmp_path, sanitize=lambda text: text)
    (tmp_path / "USER.md").write_text("Changed after snapshot.")

    assert snapshot["MEMORY.md"] == "m" * 2000
    assert snapshot["USER.md"] == "Kenz prefers concise answers."
    assert snapshot["SOUL.md"] == "Be direct."
    assert snapshot["AGENTS.md"] == "Project guidance."


def test_session_documents_ignore_symlinks_and_missing_files(tmp_path):
    from horizon.session_context import read_session_documents

    outside = tmp_path / "outside.md"
    outside.write_text("do not read")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "USER.md").symlink_to(outside)

    assert read_session_documents(workspace, sanitize=lambda text: text) == {}
