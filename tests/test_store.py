import threading
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from horizon.store import Store


def test_conversations_messages_runs_events_round_trip(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    conversation = store.create_conversation()
    assert conversation["title"] == "New conversation"
    assert store.get_conversation(conversation["id"]) == conversation
    message = store.add_message(conversation["id"], "user", "hello")
    assert message and message["content"] == "hello"
    run = store.create_run(conversation["id"], "model-a")
    assert run and run["status"] == "running"
    assert store.get_run(run["id"]) == run
    updated = store.update_run(run["id"], "completed")
    assert updated and updated["status"] == "completed"
    e1 = store.add_event(run["id"], "token", {"text": "a"})
    e2 = store.add_event(run["id"], "done", [1, True])
    assert e1 and e2 and e2["id"] > e1["id"]
    assert store.events(run["id"], after=e1["id"]) == [e2]
    assert store.messages(conversation["id"]) == [message]
    assert store.runs(conversation["id"])[0]["id"] == run["id"]
    assert store.get_conversation("missing") is None
    assert store.update_run("missing", "failed") is None
    assert store.add_message("missing", "user", "x") is None
    assert store.create_run("missing", "model") is None
    assert store.add_event("missing", "x", {}) is None


def test_memory_fts_natural_question_update_delete(tmp_path):
    store = Store(tmp_path / "memory.sqlite3")
    fact = store.add_memory("The project deploys to production on Fridays", scope="project", source="user")
    store.add_memory("The editor uses a dark color scheme")
    found = store.search_memories("When does the project deploy to production?", limit=5)
    assert fact["id"] in {m["id"] for m in found}
    edited = store.update_memory(fact["id"], "Deployment happens every Thursday")
    assert edited and edited["content"].endswith("Thursday")
    assert store.update_memory("missing", "no") is None
    assert store.delete_memory(fact["id"])
    assert not store.delete_memory(fact["id"])
    assert all(m["id"] != fact["id"] for m in store.list_memories())


def test_per_operation_connections_are_safe_across_threads(tmp_path):
    store = Store(tmp_path / "threaded.sqlite3")
    conversation = store.create_conversation()
    errors = []

    def add(index):
        try:
            store.add_message(conversation["id"], "user", str(index))
        except Exception as exc:  # surfaced after joining for a useful assertion
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len(store.messages(conversation["id"])) == 12


def test_memory_search_handles_fts_operators_as_plain_text(tmp_path):
    store = Store(tmp_path / "operators.sqlite3")
    memory = store.add_memory('Remember the word OR and "quotes" safely')
    assert memory["id"] in {m["id"] for m in store.search_memories('OR "quotes"')}


def test_startup_recovery_marks_orphan_runs_interrupted(tmp_path):
    store = Store(tmp_path / "recovery.sqlite3")
    conv = store.create_conversation()
    run = store.create_run(conv["id"], "model")
    previous = store.add_event(run["id"], "run_started", {"status": "running"})
    assert store.interrupt_running_runs() == 1
    interrupted = store.get_run(run["id"])
    assert interrupted["status"] == "interrupted"
    assert interrupted["error"] == "Process restarted"
    terminal = store.events(run["id"], after=previous["id"])
    assert len(terminal) == 1
    assert terminal[0]["kind"] == "run_failed"
    assert terminal[0]["data"] == {"status": "interrupted", "error": "Process restarted"}
    assert store.interrupt_running_runs() == 0
    assert len(store.events(run["id"])) == 2


def test_first_prompt_can_name_new_conversation(tmp_path):
    store = Store(tmp_path / "title.sqlite3")
    conversation = store.create_conversation()
    titled = store.set_conversation_title_if_default(conversation["id"], "First prompt")
    assert titled and titled["title"] == "First prompt"
    assert store.set_conversation_title_if_default(conversation["id"], "Later prompt")["title"] == "First prompt"


def test_empty_conversation_reuse_works_before_ledger_initialization(tmp_path):
    store = Store(tmp_path / "reuse.sqlite3")
    original = store.create_conversation()
    assert store.create_conversation(reuse_empty=True)["id"] == original["id"]
    store.add_message(original["id"], "user", "occupied")
    assert store.create_conversation(reuse_empty=True)["id"] != original["id"]


def _stamp(delta):
    return (datetime.now(timezone.utc) + delta).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def test_legacy_memory_migrates_as_searchable_note(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY,content TEXT NOT NULL,scope TEXT NOT NULL,source TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)")
    conn.execute("INSERT INTO memories VALUES ('legacy-id','Legacy deployment guidance','user','old-client','2025-01-01T00:00:00Z','2025-01-01T00:00:00Z')")
    conn.commit()
    conn.close()

    store = Store(path)
    row = store.list_memories()[0]
    assert row["kind"] == "note" and row["key"] is None
    assert row["scope"] == "user" and row["source"] == "old-client"
    assert row["id"] in {item["id"] for item in store.search_memories("deployment guidance")}
    assert store.prompt_memories("deployment guidance")["memories"] == []


def test_prompt_memories_scope_shadow_freshness_and_conflicts_ignore_result_cutoff(tmp_path):
    store = Store(tmp_path / "prompt-memory.sqlite3")
    repo = "11111111-1111-4111-8111-111111111111"
    other_repo = "22222222-2222-4222-8222-222222222222"
    fresh = {"checked_at": _stamp(timedelta(minutes=-1)), "expires_at": _stamp(timedelta(hours=1)),
             "repo_revision": "head-a"}
    store.add_memory("Use vim", scope="user", kind="preference", key="Editor")
    store.add_memory("Use helix", scope="project", repository_id=repo, kind="preference", key="editor")
    # The second value does not match the search term. It must still suppress
    # the first value and report only the key, regardless of the result limit.
    store.add_memory("Prefer Forge output", scope="project", repository_id=repo,
                     kind="decision", key="formatter")
    store.add_memory("Choose another tool", scope="project", repository_id=repo,
                     kind="preference", key="Formatter")
    store.add_memory("Irrelevant repo fact", scope="project", repository_id=other_repo,
                     kind="fact", key="deployment", **fresh)
    unknown = store.add_memory("Unknown repo fact", scope="project", repository_id=repo,
                               kind="fact", key="unknown", **fresh)
    with store._connection() as conn:
        conn.execute("UPDATE memories SET checked_at=NULL WHERE id=?", (unknown["id"],))
    store.add_memory("Expired repo fact", scope="project", repository_id=repo,
                     kind="fact", key="expired", checked_at=_stamp(timedelta(hours=-2)),
                     expires_at=_stamp(timedelta(hours=-1)), repo_revision="head-a")
    store.add_memory("Changed repo fact", scope="project", repository_id=repo,
                     kind="fact", key="changed", **fresh)
    store.add_memory("Generic project note", scope="project", kind="decision", key="generic")

    result = store.prompt_memories("Forge", repository_id=repo, repo_revision="head-a", limit=1)
    assert result["memories"] == []
    assert result["conflicts"] == ["formatter"]

    scoped = store.prompt_memories("editor", repository_id=repo, repo_revision="head-a")
    assert [item["content"] for item in scoped["memories"]] == ["Use helix"]
    assert scoped["conflicts"] == []
    unscoped = store.prompt_memories("editor")["memories"]
    assert [item["content"] for item in unscoped] == ["Use vim"]
    assert store.prompt_memories("unknown", repository_id=repo, repo_revision="head-a")["memories"] == []
    assert store.prompt_memories("expired", repository_id=repo, repo_revision="head-a")["memories"] == []
    assert store.prompt_memories("changed", repository_id=repo, repo_revision="head-b")["memories"] == []
    assert store.prompt_memories("generic", repository_id=repo, repo_revision="head-a")["memories"] == []
    assert store.prompt_memories("irrelevant", repository_id=repo, repo_revision="head-a")["memories"] == []
    assert store.prompt_memories("the and or", repository_id=repo)["memories"] == []


def test_structured_memory_replacement_is_atomic_and_patch_preserves_history(tmp_path):
    store = Store(tmp_path / "replace.sqlite3")
    original = store.add_memory("Use Python", scope="user", kind="preference", key="language")
    replacement = store.add_memory("Use Rust", scope="user", kind="preference", key="language",
                                   supersedes_id=original["id"])
    history = {item["id"]: item for item in store.list_memories()}
    assert history[original["id"]]["superseded_by"] == replacement["id"]
    assert replacement["supersedes_id"] == original["id"]
    assert store.prompt_memories("language")["memories"][0]["content"] == "Use Rust"
    edited = store.update_memory(replacement["id"], "Use Go")
    history = {item["id"]: item for item in store.list_memories()}
    assert edited["content"] == "Use Go" and edited["id"] != replacement["id"]
    assert history[replacement["id"]]["superseded_by"] == edited["id"]
    try:
        store.add_memory("Wrong scope", scope="project", kind="preference", key="language",
                         supersedes_id=edited["id"])
    except ValueError:
        pass
    else:
        raise AssertionError("replacement with a different scope must fail")


def test_prompt_memory_keys_use_unicode_casefold_and_content_values_are_exact(tmp_path):
    store = Store(tmp_path / "unicode-key.sqlite3")
    store.add_memory("Use /opt/Tool", scope="user", kind="preference", key="Straße")
    store.add_memory("Use /opt/tool", scope="user", kind="decision", key="STRASSE")
    result = store.prompt_memories("tool")
    assert result["memories"] == []
    assert result["conflicts"] == ["strasse"]


def test_fact_patch_preserves_history_but_clears_freshness(tmp_path):
    store = Store(tmp_path / "fact-edit.sqlite3")
    fact = store.add_memory("The route is open", scope="user", kind="fact", key="route",
                            checked_at=_stamp(timedelta(minutes=-1)),
                            expires_at=_stamp(timedelta(hours=1)))
    edited = store.update_memory(fact["id"], "The route is closed")
    history = {item["id"]: item for item in store.list_memories()}
    assert edited["id"] != fact["id"] and edited["checked_at"] is None
    assert history[fact["id"]]["superseded_by"] == edited["id"]
    assert store.prompt_memories("route")["memories"] == []


def test_prompt_scope_is_applied_before_bounded_search_cutoff(tmp_path):
    store = Store(tmp_path / "prompt-cutoff.sqlite3")
    repo = "11111111-1111-4111-8111-111111111111"
    other_repo = "22222222-2222-4222-8222-222222222222"
    now = _stamp(timedelta(0))
    target = store.add_memory("needle target", scope="project", repository_id=repo,
                              kind="preference", key="target")

    def distractors(conn):
        for index in range(505):
            ident = str(uuid.uuid4())
            key = f"distractor-{index}"
            conn.execute("INSERT INTO memories (id,content,scope,source,created_at,updated_at,kind,memory_key,memory_key_norm) "
                         "VALUES (?,?, 'project','test','2030-01-01T00:00:00.000Z',?,'preference',?,?)",
                         (ident, f"needle distractor {index}", now, key, key.casefold()))
            conn.execute("INSERT INTO memory_projects VALUES (?,?)", (ident, other_repo))
    store._transaction(distractors)

    result = store.prompt_memories("needle", repository_id=repo)
    assert [item["id"] for item in result["memories"]] == [target["id"]]


def test_state_directory_and_database_are_private(tmp_path):
    import os
    import stat

    path = tmp_path / "state" / "h.sqlite3"
    Store(path)
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    os.chmod(path, 0o644)
    store = Store(path)
    store.create_conversation("x")
    for suffix in ("", "-wal", "-shm"):
        candidate = type(path)(str(path) + suffix)
        if candidate.exists():
            assert stat.S_IMODE(os.stat(candidate).st_mode) & 0o077 == 0
