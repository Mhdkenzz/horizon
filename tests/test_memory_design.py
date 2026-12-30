"""Automatic SQLite memory beside owner-edited MEMORY.md/USER.md, and the post-task check."""

import asyncio
import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.codex import RUN_ID, THREAD_SCOPE
from horizon.memory import (EXTRACTION_PROMPT, MAX_AUTO_MEMORIES, RECURRING_CONVERSATIONS, parse_memory_items,
                            recall_memories, store_auto_memories)
from horizon.providers import Provider
from horizon.runtime import Runtime
from horizon.runtime_after import (EXTRACTION_CURRENT_CHARS, EXTRACTION_HISTORY_ASSISTANTS, EXTRACTION_HISTORY_CHARS,
                                   EXTRACTION_HISTORY_USERS, EXTRACTION_KNOWN_CHARS, EXTRACTION_KNOWN_LIMIT,
                                   EXTRACTION_TRANSCRIPT_CHARS, POST_TASK_CHECK_PROMPT, _parse_check)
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


async def test_wait_background_does_not_spin_on_a_finished_task(monkeypatch):
    runtime = object.__new__(Runtime)
    runtime.auto_memory, runtime.post_task_check, runtime._after_run_tasks = False, True, set()

    async def finish(*args): pass

    runtime._after_run = finish
    runtime._schedule_after_run("run", "conversation", None, "content", "result", None, "completed")
    task = next(iter(runtime._after_run_tasks))
    gather, gathered = asyncio.gather, False

    def checked_gather(*tasks, **kwargs):
        nonlocal gathered
        assert not gathered, "wait_background() gathered a finished task twice before its callback ran"
        gathered = True
        result = gather(*tasks, **kwargs)
        if task.done() and not result.done():  # Python 3.11 yields here; emulate immediate completion.
            result = asyncio.get_running_loop().create_future()
            result.set_result(None)
        return result

    monkeypatch.setattr(asyncio, "gather", checked_gather)

    async def wait():
        assert task.done() and task in runtime._after_run_tasks
        await runtime.wait_background()

    await asyncio.create_task(wait())


def test_chat_extracts_short_one_liners_in_a_fresh_context(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    provider = ScriptProvider(extraction=json.dumps([TABS]))
    run_id = _turn(store, tmp_path / "ws", provider, "I prefer tabs over spaces for indentation. Format this file.")

    [memory] = store.list_memories()
    assert (memory["content"], memory["source"], memory["key"]) == (TABS["text"], "auto", "topic:indentation-style")
    assert store.events(run_id, kind="memories_saved")[0]["data"]["ids"] == [memory["id"]]
    # The run's own answer and Codex thread scope are not sent to extraction.
    assert provider.side_context == [(None, None)]
    brief = json.loads(provider.side_requests[0][1]["content"])
    assert "Format this file" in brief["current_user_message"]
    assert brief["recent_messages"] == []


def test_opt_out_and_untrusted_conversations_save_nothing(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    provider = ScriptProvider(extraction=json.dumps([TABS]))
    _turn(store, tmp_path / "ws", provider, "I prefer tabs over spaces for indentation.", auto_memory=False)
    assert provider.side_requests == [] and store.list_memories() == []

    conversation = store.create_conversation()["id"]
    first = _turn(store, tmp_path / "ws", ScriptProvider(), "Look something up.", conversation, auto_memory=False)
    store.add_event(first, "tool_started", {"tool": "web_fetch"})
    for _ in range(EXTRACTION_HISTORY_USERS):
        _turn(store, tmp_path / "ws", ScriptProvider(), "A later unrelated message.", conversation, auto_memory=False)
    _turn(store, tmp_path / "ws", provider, "I prefer tabs over spaces for indentation.", conversation)
    assert provider.side_requests == [] and store.list_memories() == []


def test_missed_fact_two_user_messages_back_is_saved_but_assistant_cannot_supply_evidence(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    conversation = store.create_conversation()["id"]
    ws = tmp_path / "ws"
    assistant_fact = {**TABS, "text": "Prefers Alpine Linux", "topic": "operating-system"}
    _turn(store, ws, ScriptProvider(), "I prefer tabs over spaces for indentation.", conversation)
    _turn(store, ws, ScriptProvider(turns=[{"role": "assistant", "content": "Prefers Alpine Linux"}]),
          "I like Linux.", conversation)  # Partial overlap with assistant text does not ground its qualifier.
    store.add_message(conversation, "tool", "raw-tool-output")
    store.add_message(conversation, "assistant_tool_call", "private-tool-arguments")
    provider = ScriptProvider(extraction=json.dumps([TABS, assistant_fact]))
    _turn(store, ws, provider, "Thanks.", conversation)
    [memory] = store.list_memories()
    assert memory["content"] == TABS["text"]
    request = provider.side_requests[0][1]["content"]
    assert "Prefers Alpine Linux" in request
    assert "raw-tool-output" not in request and "private-tool-arguments" not in request
    assert len([m for m in json.loads(request)["recent_messages"] if m["role"] == "user"]) == 2


def test_extraction_budgets_transcript_known_memories_and_items(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    conversation = store.create_conversation()["id"]
    for i in range(6):
        store.add_message(conversation, "user", f"prior-{i} " + "irrelevant " * 85)
        store.add_message(conversation, "assistant", "assistant " * 150)
    for i in range(9):
        store.add_memory(f"Known coloring preference {i} " + "known description " * 6, "user", "auto")
    guesses = [{**TABS, "text": f"Prefers coloring shade {i}", "topic": f"coloring-{i}"} for i in range(9)]
    provider = ScriptProvider(extraction=json.dumps(guesses))
    run_id = _turn(store, tmp_path / "ws", provider,
                   "I prefer coloring shades 0 1 2 3 4 5 6 7 8. " + "filler " * 300, conversation)
    brief = json.loads(provider.side_requests[0][1]["content"])
    recent = brief["recent_messages"]
    assert len(brief["current_user_message"]) == EXTRACTION_CURRENT_CHARS
    assert sum(len(m["content"]) for m in recent) + len(brief["current_user_message"]) <= EXTRACTION_TRANSCRIPT_CHARS
    assert all(len(m["content"]) <= EXTRACTION_HISTORY_CHARS for m in recent)
    assert sum(m["role"] == "user" for m in recent) == EXTRACTION_HISTORY_USERS
    assert sum(m["role"] == "assistant" for m in recent) <= EXTRACTION_HISTORY_ASSISTANTS
    assert 0 < len(brief["known_memories"]) <= EXTRACTION_KNOWN_LIMIT
    assert sum(map(len, brief["known_memories"])) <= EXTRACTION_KNOWN_CHARS
    [event] = store.events(run_id, kind="memories_saved")
    assert len(event["data"]["ids"]) == MAX_AUTO_MEMORIES


@pytest.mark.parametrize("topic", ["indentation-style", None])
def test_bare_indentation_change_keeps_unrelated_preferences_and_audits_replacement(tmp_path, topic):
    store = Store(tmp_path / "db.sqlite3")
    tabs = {**TABS, "text": "Prefers tabs"}
    if topic is None:
        tabs.pop("topic")
    spaces = {**tabs, "text": "Prefers spaces"}
    other = {**tabs, "text": "Likes editor snippets"}  # Even a reused topic slug alone is insufficient.
    [old] = store_auto_memories(store, [tabs], user_text="I prefer tabs")
    [unrelated] = store_auto_memories(store, [other], user_text="I like editor snippets")
    [new] = store_auto_memories(store, [spaces], user_text="I now prefer spaces")
    by_id = {m["id"]: m for m in store.list_memories()}
    assert by_id[old["id"]]["superseded_by"] == new["id"] and new["supersedes_id"] == old["id"]
    assert {m["id"] for m in by_id.values() if not m["superseded_by"]} == {new["id"], unrelated["id"]}


@pytest.mark.parametrize("topic,kind,old_text,old_message,new_text,new_message", [
    ("answer-length", "preference", "Prefers detailed answers", "I prefer detailed answers.",
     "Prefers concise answers", "I now prefer concise answers."),
    ("programming-language", "preference", "Prefers Python", "I prefer Python.",
     "Prefers Rust", "I now prefer Rust."),
    ("editor", "preference", "Uses VS Code as editor", "I use VS Code as editor.",
     "Uses Neovim as editor", "I now use Neovim as editor."),
    ("language", "preference", "Likes Python", "I like Python.", "Likes Rust", "I now like Rust."),
    ("test-runner", "decision", "Decided on pytest for testing", "We decided on pytest for testing.",
     "Decided on unittest for testing", "We decided on unittest for testing."),
    ("service-language", "preference", "Uses Python for services", "I use Python for services.",
     "Uses Go for services", "I now use Go for services."),
], ids=["answer-length", "language", "editor", "likes", "decision", "short-object"])
def test_fresh_same_topic_choice_supersedes_with_audit_links(
    tmp_path, topic, kind, old_text, old_message, new_text, new_message,
):
    store = Store(tmp_path / "db.sqlite3")
    item = {"text": old_text, "scope": "user", "kind": kind, "topic": topic}
    [old] = store_auto_memories(store, [item], user_text=old_message)
    change = {**item, "text": new_text}
    assert store_auto_memories(store, [change], user_text=old_message) == []
    assert store_auto_memories(store, [change], user_text="Thanks.", earlier_user_texts=(new_message,)) == []
    report = {}
    [new] = store_auto_memories(store, [change], user_text=new_message, report=report)
    assert store_auto_memories(store, [change], user_text=new_message) == []  # A restatement is still a duplicate.
    rows = {row["id"]: row for row in store.list_memories()}
    assert len(rows) == 2 and new["key"] == f"topic:{topic}"
    assert rows[old["id"]]["superseded_by"] == new["id"] and new["supersedes_id"] == old["id"]
    assert report["replaced"] == [{"old": old["id"], "new": new["id"]}]


@pytest.mark.parametrize("old_kind,new_kind,old_topic,new_topic,old_text,old_message,new_text,new_message", [
    ("preference", "preference", "language", "language", "Uses Python for scripts", "I use Python for scripts.",
     "Uses Go for services", "I use Go for services."),
    ("preference", "preference", "language", "language", "Uses Python as shell for scripts",
     "I use Python as shell for scripts.", "Uses Go as runner for scripts", "I use Go as runner for scripts."),
    ("preference", "preference", "language", "language", "Uses Python", "I use Python.",
     "Likes Rust", "I like Rust."),
    ("preference", "preference", "scripting", "services", "Prefers Python", "I prefer Python.",
     "Prefers Rust", "I prefer Rust."),
    ("preference", "preference", None, None, "Prefers Python", "I prefer Python.",
     "Prefers Rust", "I prefer Rust."),
    ("fact", "preference", "language", "language", "Uses Python", "I use Python.",
     "Uses Rust", "I use Rust."),
    ("preference", "fact", "language", "language", "Uses Python", "I use Python.",
     "Uses Rust", "I use Rust."),
], ids=["different-for", "different-as", "different-verb", "different-topic", "no-topic", "old-fact", "new-fact"])
def test_distinct_choice_frames_coexist(
    tmp_path, old_kind, new_kind, old_topic, new_topic, old_text, old_message, new_text, new_message,
):
    store = Store(tmp_path / "db.sqlite3")
    [old] = store_auto_memories(store, [{"text": old_text, "scope": "user", "kind": old_kind, "topic": old_topic}],
                              user_text=old_message)
    [new] = store_auto_memories(store, [{"text": new_text, "scope": "user", "kind": new_kind, "topic": new_topic}],
                              user_text=new_message)
    rows = store.list_memories()
    assert len(rows) == 2 and {row["id"] for row in rows if not row["superseded_by"]} == {old["id"], new["id"]}


def test_same_topic_choice_replacement_is_not_shadowed_by_high_overlap(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    context = "for daily local development environments across several personal test repositories"
    option = {"text": f"Uses Python beta {context}", "kind": "preference", "scope": "user", "topic": "runtime"}
    [old] = store_auto_memories(store, [option], user_text=f"I use Python beta {context}.")
    nearby = store.add_memory(f"Uses Python stable {context} on Windows", scope="user", source="auto",
                              kind="preference", key="topic:runtime")
    [new] = store_auto_memories(store, [{**option, "text": f"Uses Python stable {context}"}],
                              user_text=f"I now use Python stable {context}.")
    rows = {row["id"]: row for row in store.list_memories()}
    assert rows[old["id"]]["superseded_by"] == new["id"] and new["supersedes_id"] == old["id"]
    assert rows[nearby["id"]]["superseded_by"] is None


def test_in_batch_replacement_has_audit_links_to_real_rows(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    earlier = {"text": "Main laptop is a ThinkPad", "kind": "fact", "scope": "user", "topic": "main-laptop"}
    later = {**earlier, "text": "Main laptop is a MacBook"}
    report = {}
    # Both items make it past the lexical evidence gate; the later candidate supersedes the written row.
    old, new = store_auto_memories(store, [earlier, later], user_text="My main laptop changed from ThinkPad to MacBook.",
                                   report=report)
    rows = {m["id"]: m for m in store.list_memories()}
    assert rows[old["id"]]["superseded_by"] == new["id"] and new["supersedes_id"] == old["id"]
    assert report["replaced"] == [{"old": old["id"], "new": new["id"]}]


def test_negation_is_not_shadowed_by_a_high_overlap_duplicate(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    body = "Docker for daily local development environments across several personal test repositories"
    positive = {"text": f"Uses {body}", "kind": "fact", "scope": "user"}
    negative = {**positive, "text": f"Never uses {body}"}
    report = {}
    [old] = store_auto_memories(store, [positive], user_text=f"I use {body}.")
    [new] = store_auto_memories(store, [negative], user_text=f"I never use {body}.", report=report)
    rows = {m["id"]: m for m in store.list_memories()}
    assert rows[old["id"]]["superseded_by"] == new["id"]
    assert new["supersedes_id"] == old["id"]
    assert report["replaced"] == [{"old": old["id"], "new": new["id"]}]


def test_superseded_value_does_not_replay_but_a_fresh_switch_back_does(tmp_path):
    path = tmp_path / "db.sqlite3"
    store = Store(path)
    conversation = store.create_conversation()["id"]
    ws = tmp_path / "ws"
    old_provider = ScriptProvider(extraction=json.dumps([TABS]))
    _turn(store, ws, old_provider, "I prefer tabs over spaces for indentation.", conversation)
    new_fact = {**TABS, "text": "Prefers spaces over tabs for indentation"}
    correction = ScriptProvider(extraction=json.dumps([new_fact]))
    _turn(store, ws, correction, "I now prefer spaces over tabs for indentation.", conversation)
    store = Store(path)  # Deduplication and supersession survive reopening the database.
    _turn(store, ws, old_provider, "Why tabs?", conversation)
    _turn(store, ws, old_provider, "I previously preferred tabs over spaces for indentation.", conversation)
    assert len(store.list_memories()) == 2
    assert json.loads(old_provider.side_requests[-1][1]["content"])["known_memories"] == [new_fact["text"]]
    _turn(store, ws, old_provider, "I used to prefer spaces, but now I prefer tabs over spaces for indentation.", conversation)
    rows = store.list_memories()
    [current] = [m for m in rows if not m["superseded_by"]]
    assert len(rows) == 3 and current["content"] == TABS["text"] and current["supersedes_id"]


def test_conflicting_recent_user_turn_blocks_replay_even_when_neither_value_was_saved(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    tabs = {**TABS, "text": "Prefers tabs"}
    assert not store_auto_memories(store, [tabs], user_text="Thanks.", earlier_user_texts=(
        "I prefer tabs.", "Switch to spaces for indentation now."))
    assert store.list_memories() == []


def test_a_replayed_duplicate_does_not_refresh_its_sighting(tmp_path, monkeypatch):
    store = Store(tmp_path / "db.sqlite3")
    now = "2025-01-01T00:00:00.000Z"
    monkeypatch.setattr("horizon.store._now", lambda: now)
    said = "I prefer tabs over spaces for indentation"
    [old] = store_auto_memories(store, [TABS], user_text=said, conversation_id="c1")
    now = "2025-04-02T00:00:00.000Z"
    assert store_auto_memories(store, [TABS], user_text="Continue.", earlier_user_texts=(said,), conversation_id="c1") == []
    with store._connection() as conn:
        seen_at, = conn.execute("SELECT seen_at FROM memory_sightings WHERE memory_id=?", (old["id"],)).fetchone()
    assert seen_at == "2025-01-01T00:00:00.000Z"
    assert store_auto_memories(store, [TABS], user_text=said, conversation_id="c1") == []
    with store._connection() as conn:
        seen_at, = conn.execute("SELECT seen_at FROM memory_sightings WHERE memory_id=?", (old["id"],)).fetchone()
    assert seen_at == now


async def test_an_overtaken_extraction_cannot_overwrite_the_newer_user_statement(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    conversation = store.create_conversation()["id"]
    started, release = asyncio.Event(), asyncio.Event()
    spaces = {**TABS, "text": "Prefers spaces over tabs for indentation"}

    class DelayedProvider(ScriptProvider):
        async def complete(self, messages, tools=None, model=None):
            if messages[0]["content"] == EXTRACTION_PROMPT:
                current = json.loads(messages[1]["content"])["current_user_message"]
                item = spaces
                if "prefer tabs" in current:
                    started.set()
                    await release.wait()
                    item = TABS
                return {"role": "assistant", "content": json.dumps([item])}
            return await super().complete(messages, tools, model)

    runtime = Runtime(store, Toolbox(tmp_path / "ws"), DelayedProvider(), auto_memory=True, post_task_check=False)
    try:
        [older, newer] = ["I prefer tabs over spaces for indentation.", "I prefer spaces over tabs for indentation."]
        first = runtime.start(conversation, older)["id"]
        async with asyncio.timeout(5):
            await started.wait()
            second = runtime.start(conversation, newer)["id"]
            await runtime.tasks[second]
            while not store.events(second, kind="memories_saved"):
                await asyncio.sleep(0.01)
    finally:
        release.set()
        await runtime.wait_background()
        await runtime.close()
    [only] = store.list_memories()
    assert only["content"] == spaces["text"]
    assert not store.events(first, kind="memories_saved")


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


@pytest.mark.parametrize("topic", [None, "theme"])
def test_light_mode_replaces_dark_mode_but_preserves_other_preferences(tmp_path, topic):
    store = Store(tmp_path / "db.sqlite3")
    preference = {"kind": "preference", "scope": "user", **({"topic": topic} if topic else {})}
    [dark] = store_auto_memories(store, [{**preference, "text": "Likes dark mode"}],
                               user_text="I like dark mode.")
    [editor] = store_auto_memories(store, [{**preference, "text": "Likes dark mode for editing"}],
                                 user_text="I like dark mode for editing.")
    [light] = store_auto_memories(store, [{**preference, "text": "Prefers light mode"}],
                                user_text="I now prefer light mode.")
    rows = {row["id"]: row for row in store.list_memories()}
    assert rows[dark["id"]]["superseded_by"] == light["id"]
    assert light["supersedes_id"] == dark["id"]
    assert rows[editor["id"]]["superseded_by"] is None


def test_replacement_stays_within_scope_and_spares_verification_facts(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    project = store_auto_memories(store, [{**TABS, "scope": "project", "kind": "decision"}], repository_id="repo-a",
                                  user_text="We decided on tabs over spaces for indentation")[0]
    store_auto_memories(store, [{**TABS, "text": "Prefers spaces over tabs for indentation"}],
                        user_text="I prefer spaces over tabs for indentation")
    verified = store.record_verification_fact(
        content="Uses tabs for indentation", repository_id="repo-b", key="topic:indentation-style",
        command_id="indent-check", revision="revision-1", checked_at="2025-01-01T00:00:00.000Z",
        expires_at="2030-01-01T00:00:00.000Z", receipt_step_id="receipt", passed=True)
    assert verified is not None
    store_auto_memories(store, [{**TABS, "text": "Never uses tabs for indentation", "scope": "project"}],
                        user_text="We never use tabs for indentation", repository_id="repo-b")
    rows = {row["id"]: row for row in store.list_memories()}
    assert rows[project["id"]]["superseded_by"] is None
    assert rows[verified["id"]]["superseded_by"] is None
    assert store.verification_fact("repo-b", "indent-check", "revision-1")["id"] == verified["id"]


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
    memory = store.add_memory(TABS["text"], scope="user", source="auto", kind="preference", key="topic:x")
    suggestion = store.add_suggestion("memory_md", TABS["text"], memory_id=memory["id"])
    assert suggestion is not None
    with TestClient(create_app(database, tmp_path / "ws"), base_url="http://localhost") as client:
        response = client.post(f"/api/suggestions/{suggestion['id']}/accept")
        assert response.status_code == 409 and "would exceed" in response.json()["detail"]
    assert store.suggestion(suggestion["id"])["status"] == "pending"
    assert read_owner_document(store.owner_root, "MEMORY.md") == "x" * 1_990


def test_startup_prunes_old_dismissals_without_resuggesting_the_same_memory(tmp_path, monkeypatch):
    database = tmp_path / "state" / "db.sqlite3"
    store = Store(database)
    memory = store.add_memory(TABS["text"], scope="user", source="auto", kind="preference", key="topic:x")
    monkeypatch.setattr("horizon.store._now", lambda: "2025-01-01T00:00:00.000Z")
    old = store.add_suggestion("memory_md", memory["content"], memory_id=memory["id"])
    assert old is not None
    store.decide_suggestion(old["id"], "dismissed")
    accepted = store.add_suggestion("improvement", "An old accepted suggestion")
    assert accepted is not None
    store.decide_suggestion(accepted["id"], "accepted")
    pending = store.add_suggestion("improvement", "An old pending suggestion")
    recent = store.add_suggestion("improvement", "Old creation date, recent dismissal")
    assert pending is not None and recent is not None
    store.record_memory_sighting(memory["id"], "old")

    monkeypatch.setattr("horizon.store._now", lambda: "2025-01-02T00:00:00.000Z")
    store.decide_suggestion(recent["id"], "dismissed")
    store.record_memory_sighting(memory["id"], "boundary")
    monkeypatch.setattr("horizon.store._now", lambda: "2025-04-02T00:00:00.000Z")

    with TestClient(create_app(database, tmp_path / "ws"), base_url="http://localhost") as client:
        listed = client.get("/api/suggestions").raise_for_status().json()["suggestions"]
        assert {row["id"] for row in listed} == {accepted["id"], pending["id"], recent["id"]}
    with store._connection() as conn:
        assert [row[0] for row in conn.execute("SELECT conversation_id FROM memory_sightings")] == ["boundary"]
    assert store.list_memories()[0]["id"] == memory["id"]
    assert store.add_suggestion("memory_md", memory["content"], memory_id=memory["id"]) is None


def test_only_recent_distinct_conversations_count_toward_recurrence(tmp_path, monkeypatch):
    store = Store(tmp_path / "state" / "db.sqlite3")
    monkeypatch.setattr("horizon.store._now", lambda: "2025-01-01T00:00:00.000Z")
    memory = store.add_memory(TABS["text"], scope="user", source="auto", kind="preference", key="topic:x")
    assert store.record_memory_sighting(memory["id"], "old-1") == 1
    assert store.record_memory_sighting(memory["id"], "old-2") == 2

    monkeypatch.setattr("horizon.store._now", lambda: "2025-04-02T00:00:00.000Z")
    assert store.record_memory_sighting(memory["id"], "old-1") == 1  # A fresh sighting refreshes the row.
    assert store.record_memory_sighting(memory["id"], "old-1") == 1
    assert store.record_memory_sighting(memory["id"], "new-1") == 2
    assert store.record_memory_sighting(memory["id"], "new-2") == 3


def test_project_recurrence_does_not_offer_global_memory(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    item = {**TABS, "scope": "project", "kind": "decision"}
    for index in range(RECURRING_CONVERSATIONS):
        store_auto_memories(store, [item], user_text="We prefer tabs over spaces for indentation",
                            repository_id="repo-a", conversation_id=f"c{index}")
    [memory] = store.list_memories()
    assert memory["repository_id"] == "repo-a"
    assert store.suggestions() == []


def test_accept_does_not_promote_a_superseded_memory(tmp_path):
    database = tmp_path / "state" / "db.sqlite3"
    store = Store(database)
    old = store_auto_memories(store, [TABS], user_text="I prefer tabs over spaces for indentation")[0]
    suggestion = store.add_suggestion("memory_md", old["content"], memory_id=old["id"])
    assert suggestion is not None
    store_auto_memories(store, [{**TABS, "text": "Prefers spaces over tabs for indentation"}],
                        user_text="I now prefer spaces over tabs for indentation")
    with TestClient(create_app(database, tmp_path / "ws"), base_url="http://localhost") as client:
        response = client.post(f"/api/suggestions/{suggestion['id']}/accept")
        assert response.status_code == 409 and "no longer current" in response.json()["detail"]
        assert client.post(f"/api/suggestions/{suggestion['id']}/dismiss").status_code == 200
    assert read_owner_document(database.parent, "MEMORY.md") == ""


async def test_suggestion_acceptance_does_not_clobber_a_concurrent_owner_edit(tmp_path, monkeypatch):
    database = tmp_path / "state" / "db.sqlite3"
    app = create_app(database, tmp_path / "ws")
    store = app.state.store
    memory = store.add_memory(TABS["text"], scope="user", source="auto", kind="preference", key="topic:x")
    suggestion = store.add_suggestion("memory_md", TABS["text"], memory_id=memory["id"])
    assert suggestion is not None
    read_started = asyncio.Event()
    editor_arrived = asyncio.Event()
    release_read = threading.Event()
    loop = asyncio.get_running_loop()

    def pause_first_read(root, name):
        content = read_owner_document(root, name)
        if not release_read.is_set():
            loop.call_soon_threadsafe(read_started.set)
            assert release_read.wait(timeout=5)
        return content

    @app.middleware("http")
    async def track_edit(request, call_next):
        if request.method == "PUT":
            editor_arrived.set()
        return await call_next(request)

    monkeypatch.setattr("horizon.api.read_owner_document_to_change", pause_first_read)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        accept = asyncio.create_task(client.post(f"/api/suggestions/{suggestion['id']}/accept"))
        await asyncio.wait_for(read_started.wait(), timeout=5)
        edit = asyncio.create_task(client.put("/api/memory/documents/MEMORY.md", json={"content": "- Owner edit\n"}))
        try:
            await asyncio.wait_for(editor_arrived.wait(), timeout=5)
            done, _ = await asyncio.wait([edit], timeout=0.25)
            assert not done  # The PUT must wait for the in-flight read/append to finish.
        finally:
            release_read.set()
            responses = await asyncio.gather(accept, edit)
        assert [response.status_code for response in responses] == [200, 200]
    assert read_owner_document(database.parent, "MEMORY.md") == "- Owner edit\n"


async def test_suggestion_retention_runs_again_without_restarting(tmp_path, monkeypatch):
    now = "2025-01-01T00:00:00.000Z"
    monkeypatch.setattr("horizon.store._now", lambda: now)
    monkeypatch.setattr("horizon.api.MEMORY_PRUNE_INTERVAL", 0.05)
    app = create_app(tmp_path / "state" / "db.sqlite3", tmp_path / "ws")
    store = app.state.store
    suggestion = store.add_suggestion("improvement", "A suggestion that will age out")
    assert suggestion is not None
    store.decide_suggestion(suggestion["id"], "dismissed")

    async with app.router.lifespan_context(app):
        assert store.suggestion(suggestion["id"]) is not None
        now = "2025-04-02T00:00:00.000Z"
        async with asyncio.timeout(5):
            while store.suggestion(suggestion["id"]) is not None:
                await asyncio.sleep(0.05)


async def test_promotion_and_automatic_correction_are_serialized(tmp_path, monkeypatch):
    database = tmp_path / "state" / "db.sqlite3"
    app = create_app(database, tmp_path / "ws")
    store = app.state.store
    old = store_auto_memories(store, [TABS], user_text="I prefer tabs over spaces for indentation")[0]
    suggestion = store.add_suggestion("memory_md", old["content"], memory_id=old["id"])
    assert suggestion is not None
    another_writer = Store(database)
    loop = asyncio.get_running_loop()
    append_started = asyncio.Event()
    correction_started = asyncio.Event()
    release_append = threading.Event()

    def pause_before_append(root, name, content):
        loop.call_soon_threadsafe(append_started.set)
        assert release_append.wait(timeout=5)
        write_owner_document(root, name, content)

    def correct():
        loop.call_soon_threadsafe(correction_started.set)
        return store_auto_memories(another_writer, [{**TABS, "text": "Prefers spaces over tabs for indentation"}],
                                   user_text="I now prefer spaces over tabs for indentation")

    monkeypatch.setattr("horizon.api.write_owner_document", pause_before_append)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        accept = asyncio.create_task(client.post(f"/api/suggestions/{suggestion['id']}/accept"))
        await asyncio.wait_for(append_started.wait(), timeout=5)
        correction = asyncio.create_task(asyncio.to_thread(correct))
        try:
            await asyncio.wait_for(correction_started.wait(), timeout=5)
            done, _ = await asyncio.wait([correction], timeout=0.25)
            assert not done  # A different DB connection cannot change eligibility mid-promotion.
        finally:
            release_append.set()
            response, replacements = await asyncio.gather(accept, correction)
    assert response.status_code == 200
    [new] = replacements
    assert {row["id"]: row for row in store.list_memories()}[old["id"]]["superseded_by"] == new["id"]
    assert read_owner_document(database.parent, "MEMORY.md") == f"- {old['content']}\n"
