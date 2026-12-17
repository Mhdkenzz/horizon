"""Automatic SQLite memory beside owner-edited MEMORY.md/USER.md, and the post-task check."""

import asyncio
import json

from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.codex import RUN_ID, THREAD_SCOPE
from horizon.memory import EXTRACTION_PROMPT, RECURRING_CONVERSATIONS, parse_memory_items, recall_memories, store_auto_memories
from horizon.providers import Provider
from horizon.runtime import Runtime
from horizon.runtime_after import POST_TASK_CHECK_PROMPT, _parse_check
from horizon.session_context import read_owner_document, write_owner_document
from horizon.store import Store
from horizon.tools import Toolbox

TABS = {"text": "Prefers tabs over spaces for indentation", "kind": "preference", "scope": "user",
        "topic": "indentation-style"}


class ScriptProvider(Provider):
    """Answers run turns with ``turns`` and side calls (extraction, post-task check) with fixed replies."""
    provider_id = "test"
    model = "test"
    profile = None

    def __init__(self, turns=None, extraction="[]", check="{}"):
        self.turns = list(turns or [{"role": "assistant", "content": "Done."}])
        self.extraction, self.check = extraction, check
        self.run_requests, self.side_requests, self.side_context = [], [], []

    async def complete(self, messages, tools=None, model=None):
        system = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        if system in (EXTRACTION_PROMPT, POST_TASK_CHECK_PROMPT):
            self.side_requests.append(messages)
            self.side_context.append((RUN_ID.get(), THREAD_SCOPE.get()))
            content = self.extraction if system == EXTRACTION_PROMPT else self.check
            return {"role": "assistant", "content": content}
        self.run_requests.append(messages)
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]


def _turn(store, workspace, provider, content, conversation=None, **options):
    options.setdefault("auto_memory", True)
    options.setdefault("post_task_check", False)

    async def go():
        runtime = Runtime(store, Toolbox(workspace), provider, **options)
        conversation_id = conversation or store.create_conversation()["id"]
        run_id = runtime.start(conversation_id, content)["id"]
        await runtime.tasks[run_id]
        await runtime.wait_background()
        await runtime.close()
        assert store.get_run(run_id)["status"] == "completed"
        return run_id

    return asyncio.run(go())


def _developer_text(messages):
    return "\n".join(str(item.get("content", "")) for item in messages if item.get("role") == "developer")


def test_chat_extracts_short_one_liners_in_a_fresh_context(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    provider = ScriptProvider(extraction=json.dumps([TABS]))
    run_id = _turn(store, tmp_path / "ws", provider, "I prefer tabs over spaces for indentation. Format this file.")

    [memory] = store.list_memories()
    assert (memory["content"], memory["source"], memory["key"]) == (TABS["text"], "auto", "topic:indentation-style")
    assert store.events(run_id, kind="memories_saved")[0]["data"]["ids"] == [memory["id"]]
    # Extraction sees only the user's own message, never the run's Codex thread scope.
    assert provider.side_context == [(None, None)]
    assert "Format this file" in provider.side_requests[0][1]["content"]


def test_opt_out_and_untrusted_conversations_save_nothing(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    provider = ScriptProvider(extraction=json.dumps([TABS]))
    _turn(store, tmp_path / "ws", provider, "I prefer tabs over spaces for indentation.", auto_memory=False)
    assert provider.side_requests == [] and store.list_memories() == []

    conversation = store.create_conversation()["id"]
    first = _turn(store, tmp_path / "ws", ScriptProvider(), "Look something up.", conversation, auto_memory=False)
    store.add_event(first, "tool_started", {"tool": "web_fetch"})
    _turn(store, tmp_path / "ws", provider, "I prefer tabs over spaces for indentation.", conversation)
    assert provider.side_requests == [] and store.list_memories() == []


def test_newer_fact_replaces_the_one_it_contradicts(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    old = store_auto_memories(store, [TABS], user_text="I prefer tabs over spaces for indentation")[0]
    report = {}
    new = store_auto_memories(store, [{**TABS, "text": "Prefers spaces over tabs for indentation"}],
                              user_text="Actually I now prefer spaces over tabs for indentation", report=report)[0]
    rows = {row["id"]: row for row in store.list_memories()}
    assert rows[old["id"]]["superseded_by"] == new["id"]
    assert report["replaced"] == [{"old": old["id"], "new": new["id"]}]

    # The same statement negated, and a new value under the same topic, also replace.
    docker = store_auto_memories(store, [{"text": "Uses Docker for local development", "kind": "fact",
                                          "scope": "user"}], user_text="I use Docker for local development")[0]
    no_docker = store_auto_memories(store, [{"text": "Does not use Docker for local development", "kind": "fact",
                                             "scope": "user"}],
                                    user_text="I don't use Docker for local development anymore")[0]
    laptop = store_auto_memories(store, [{"text": "Main laptop is a ThinkPad", "kind": "fact", "scope": "user",
                                          "topic": "main-laptop"}], user_text="My main laptop is a ThinkPad")[0]
    macbook = store_auto_memories(store, [{"text": "Main laptop is a MacBook", "kind": "fact", "scope": "user",
                                           "topic": "main-laptop"}], user_text="My main laptop is a MacBook now")[0]
    # A shared but vague topic slug with nothing else in common replaces nothing.
    store_auto_memories(store, [{"text": "Drinks green tea every morning", "kind": "fact", "scope": "user",
                                 "topic": "main-laptop"}], user_text="I drink green tea every morning")
    rows = {row["id"]: row for row in store.list_memories()}
    assert rows[docker["id"]]["superseded_by"] == no_docker["id"]
    assert rows[laptop["id"]]["superseded_by"] == macbook["id"]
    current = {row["content"] for row in rows.values() if not row["superseded_by"]}
    assert current == {"Prefers spaces over tabs for indentation", "Does not use Docker for local development",
                       "Main laptop is a MacBook", "Drinks green tea every morning"}


def test_replacement_stays_within_scope_and_spares_verification_facts(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    project = store_auto_memories(store, [{**TABS, "scope": "project", "kind": "decision"}], repository_id="repo-a",
                                  user_text="We decided on tabs over spaces for indentation")[0]
    store_auto_memories(store, [{**TABS, "text": "Prefers spaces over tabs for indentation"}],
                        user_text="I prefer spaces over tabs for indentation")
    assert {row["id"]: row for row in store.list_memories()}[project["id"]]["superseded_by"] is None


def test_recurring_fact_is_suggested_for_memory_md_once(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    user_text = "I prefer tabs over spaces for indentation"
    reports = []
    for conversation in ["c1", "c1", *[f"c{n}" for n in range(2, RECURRING_CONVERSATIONS + 2)]]:
        report = {}
        store_auto_memories(store, [TABS], user_text=user_text, conversation_id=conversation, report=report)
        reports.append(report)
    assert len(store.list_memories()) == 1
    suggested = [item for report in reports for item in report.get("suggestions", [])]
    assert [item["text"] for item in suggested] == [TABS["text"]]
    # The repeat in conversation c1 did not count; the threshold was reached at the third distinct one.
    assert "suggestions" in reports[RECURRING_CONVERSATIONS] and not any(reports[:RECURRING_CONVERSATIONS])
    assert [item["kind"] for item in store.suggestions("pending")] == ["memory_md"]


def test_recall_only_when_a_message_needs_it(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    store_auto_memories(store, [TABS], user_text="I prefer tabs over spaces for indentation")
    store_auto_memories(store, [{"text": "Repo builds with Bazel and remote caching", "kind": "decision",
                                 "scope": "project"}], repository_id="other-repo",
                        user_text="Our repo builds with Bazel and remote caching")

    assert [item["content"] for item in recall_memories(store, "How should I set indentation in my editor config?")] \
        == [TABS["text"]]
    assert recall_memories(store, "thanks!") == []
    assert recall_memories(store, "Can you explain how Bazel remote caching builds work?") == []

    provider = ScriptProvider()
    first = _turn(store, tmp_path / "ws", provider, "How should I set indentation in my editor config?")
    _turn(store, tmp_path / "ws", provider, "thanks!")
    assert TABS["text"] in _developer_text(provider.run_requests[0])
    assert "Saved memories that may bear" not in _developer_text(provider.run_requests[1])
    assert store.events(first, kind="memories_recalled")

    # Owner overrides drop a memory from recall.
    assert recall_memories(store, "How should I set indentation?", exclude_keys=["topic:indentation-style"]) == []


def test_post_task_check_posts_a_suggestion_and_never_sees_tool_output(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "SECRET_NAME_NOTES.txt").write_text("x")
    store = Store(tmp_path / "state" / "db.sqlite3")
    provider = ScriptProvider(
        turns=[{"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "list_files",
                                                                              "arguments": "{}"}}]},
               {"role": "assistant", "content": "All files look fine."}],
        check=json.dumps({"noticed": "The answer claimed the files look fine without reading any of them.",
                          "suggest": "Open at least one file before judging its contents."}))
    run_id = _turn(store, workspace, provider, "Check my notes files.", auto_memory=False, post_task_check=True)

    [suggestion] = store.suggestions("pending")
    assert suggestion["kind"] == "improvement" and suggestion["run_id"] == run_id
    assert suggestion["text"].startswith("Noticed: The answer claimed")
    brief = json.loads(provider.side_requests[0][1]["content"])
    assert brief["tools"] == [{"tool": "list_files", "status": brief["tools"][0]["status"]}]
    assert "SECRET_NAME_NOTES" not in provider.side_requests[0][1]["content"]
    assert store.events(run_id, kind="suggestion_created")

    # A plain answer with no tools is not reviewed.
    quiet = ScriptProvider(check=provider.check)
    _turn(store, workspace, quiet, "Say hi.", auto_memory=False, post_task_check=True)
    assert quiet.side_requests == []


def test_check_reply_parsing():
    assert _parse_check('<think>x</think> {"noticed": "Skipped the tests entirely.", "suggest": "Run pytest first."}') \
        == ("Skipped the tests entirely.", "Run pytest first.")
    assert _parse_check("{}") is None
    assert _parse_check('{"noticed": "short", "suggest": "x"}') is None
    assert parse_memory_items(json.dumps([{**TABS, "topic": "Indentation Style!"}]))[0]["topic"] == "indentation-style"


def test_suggestions_api_accepts_into_memory_md_only_on_request(tmp_path):
    database = tmp_path / "state" / "db.sqlite3"
    store = Store(database)
    write_owner_document(store.owner_root, "MEMORY.md", "- Existing note\n")
    memory = store.add_memory(TABS["text"], scope="user", source="auto", kind="preference", key="topic:x")
    suggestion = store.add_suggestion("memory_md", TABS["text"], memory_id=memory["id"])
    improvement = store.add_suggestion("improvement", "Noticed: a.\nSuggest: b.")
    assert store.add_suggestion("memory_md", TABS["text"], memory_id=memory["id"]) is None
    assert read_owner_document(store.owner_root, "MEMORY.md") == "- Existing note\n"

    with TestClient(create_app(database, tmp_path / "ws"), base_url="http://localhost") as client:
        listed = client.get("/api/suggestions", params={"status": "pending"}).json()["suggestions"]
        assert {item["id"] for item in listed} == {suggestion["id"], improvement["id"]}
        accepted = client.post(f"/api/suggestions/{suggestion['id']}/accept")
        assert accepted.status_code == 200 and accepted.json()["suggestion"]["status"] == "accepted"
        assert client.post(f"/api/suggestions/{suggestion['id']}/accept").status_code == 409
        assert client.post(f"/api/suggestions/{improvement['id']}/dismiss").json()["suggestion"]["status"] == "dismissed"
        assert client.post(f"/api/suggestions/{improvement['id']}/apply").status_code == 404
        assert client.get("/api/suggestions", params={"status": "pending"}).json()["suggestions"] == []
    assert read_owner_document(store.owner_root, "MEMORY.md") == f"- Existing note\n- {TABS['text']}\n"


def test_accept_refuses_to_overflow_memory_md(tmp_path):
    database = tmp_path / "state" / "db.sqlite3"
    store = Store(database)
    write_owner_document(store.owner_root, "MEMORY.md", "x" * 1_990)
    suggestion = store.add_suggestion("memory_md", TABS["text"], memory_id="m1")
    with TestClient(create_app(database, tmp_path / "ws"), base_url="http://localhost") as client:
        assert client.post(f"/api/suggestions/{suggestion['id']}/accept").status_code == 409
    assert store.suggestion(suggestion["id"])["status"] == "pending"
    assert read_owner_document(store.owner_root, "MEMORY.md") == "x" * 1_990
