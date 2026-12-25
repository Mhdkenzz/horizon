import threading
import sqlite3
import time
from datetime import datetime, timezone

import pytest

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


def test_memory_fts_natural_question(tmp_path):
    store = Store(tmp_path / "memory.sqlite3")
    fact = store.add_memory("The project deploys to production on Fridays", scope="project", source="user")
    store.add_memory("The editor uses a dark color scheme")
    found = store.search_memories("When does the project deploy to production?", limit=5)
    assert fact["id"] in {m["id"] for m in found}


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


def test_structured_memory_replacement_is_atomic_and_preserves_history(tmp_path):
    store = Store(tmp_path / "replace.sqlite3")
    original = store.add_memory("Use Python", scope="user", kind="preference", key="language")
    replacement = store.add_memory("Use Rust", scope="user", kind="preference", key="language",
                                   supersedes_id=original["id"])
    history = {item["id"]: item for item in store.list_memories()}
    assert history[original["id"]]["superseded_by"] == replacement["id"]
    assert replacement["supersedes_id"] == original["id"]
    try:
        store.add_memory("Wrong scope", scope="project", kind="preference", key="language",
                         supersedes_id=replacement["id"])
    except ValueError:
        pass
    else:
        raise AssertionError("replacement with a different scope must fail")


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


def test_a_long_read_does_not_hold_up_writing(tmp_path):
    path = tmp_path / "h.sqlite3"
    with sqlite3.connect(path) as old:  # A database from before the write-ahead log is moved to it.
        old.execute("CREATE TABLE anything (id)")
    old.close()
    store = Store(path)
    item = store.create_conversation("Before")
    with store._connection() as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT title FROM conversations").fetchone()[0] == "Before"
        began = time.monotonic()
        store.create_conversation("Meanwhile")
        assert time.monotonic() - began < 5
        assert reader.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1
    assert item and len(store.list_conversations()) == 2


def test_retired_skill_search_index_survives_startup_and_explicit_migration_drops_it(tmp_path):
    path = tmp_path / "skills.sqlite3"
    Store(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE VIRTUAL TABLE skills_fts USING fts5(title, description, instructions, "
                     "content='skills', content_rowid='rowid')")
    except sqlite3.OperationalError:
        conn.close()
        pytest.skip("SQLite build without FTS5")
    conn.execute("CREATE TRIGGER skills_ai AFTER INSERT ON skills BEGIN "
                 "INSERT INTO skills_fts(rowid, title, description, instructions) "
                 "VALUES (new.rowid, new.title, new.description, new.instructions); END")
    conn.commit()
    conn.close()

    def object_names():
        with sqlite3.connect(path) as check:
            return {row[0] for row in check.execute("SELECT name FROM sqlite_master")}

    # Normal startup leaves the legacy index and trigger alone, so an older server sharing the database still works.
    store = Store(path)
    assert {"skills_fts", "skills_ai"} <= object_names()
    assert store.create_skill("Legacy write", "d", "text") is not None
    store.retire_legacy_skill_search()
    assert "skills_fts" not in object_names() and "skills_ai" not in object_names()


def test_dangling_legacy_skill_trigger_is_detached_on_open_so_skill_writes_work(tmp_path):
    path = tmp_path / "dangling.sqlite3"
    Store(path)
    conn = sqlite3.connect(path)
    # A trigger whose FTS table is gone, as an interrupted or mixed-version upgrade can leave behind.
    conn.execute("CREATE TRIGGER skills_ai AFTER INSERT ON skills BEGIN "
                 "INSERT INTO skills_fts(rowid, title) VALUES (new.rowid, new.title); END")
    conn.commit()
    conn.close()
    store = Store(path)
    assert store.create_skill("After upgrade", "d", "text") is not None
    with sqlite3.connect(path) as check:
        assert "skills_ai" not in {row[0] for row in check.execute("SELECT name FROM sqlite_master")}
