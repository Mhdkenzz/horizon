import threading

from horizon.memory import store_auto_memories, supported_by
from horizon.store import Store


def test_d1_late_verification_cannot_undo_persisted_invalidation(tmp_path):
    path = tmp_path / "verification.sqlite3"
    store = Store(path)
    store.invalidate_verification_facts("repo", "command", "revision-1", "2025-01-01T00:00:02.000Z")

    # The observation watermark must survive reopening, even when no fact existed at invalidation time.
    store = Store(path)
    stale = store.record_verification_fact(
        content="late pass", repository_id="repo", key="check", command_id="command",
        revision="revision-1", checked_at="2025-01-01T00:00:01.000Z",
        expires_at="2030-01-01T00:00:00.000Z", receipt_step_id="late", passed=True)
    assert stale is None
    assert store.verification_fact("repo", "command", "revision-1") is None

    # Observation watermarks are independent for each revision.
    other_revision = store.record_verification_fact(
        content="other revision", repository_id="repo", key="check", command_id="command",
        revision="revision-2", checked_at="2025-01-01T00:00:01.000Z",
        expires_at="2030-01-01T00:00:00.000Z", receipt_step_id="other", passed=True)
    assert other_revision is not None


def test_d2_deleting_replacement_restores_prior_memory_as_current_and_editable(tmp_path):
    store = Store(tmp_path / "memory.sqlite3")
    original = store.add_memory("Prefers spaces for indentation", scope="user", kind="preference", key="editor")
    replacement = store.add_memory("Prefers tabs for indentation", scope="user", kind="preference", key="editor",
                                   supersedes_id=original["id"])

    assert store.delete_memory(replacement["id"])
    history = {row["id"]: row for row in store.list_memories()}
    assert history[original["id"]]["superseded_by"] is None
    assert [row["content"] for row in store.prompt_memories("indentation")["memories"]] == [
        "Prefers spaces for indentation"]
    edited = store.update_memory(original["id"], "Prefers a consistent indentation style")
    assert edited and edited["content"] == "Prefers a consistent indentation style"


def test_d3_auto_memory_rejects_contradictions_and_marks_reversed_comparisons_ambiguous(tmp_path, caplog):
    claim = "Prefers tabs over spaces"
    assert not supported_by(claim, "I do not use tabs for indentation")
    assert not supported_by(claim, "I prefer spaces over tabs")

    store = Store(tmp_path / "memory.sqlite3")
    assert store_auto_memories(store, [{"text": claim, "kind": "preference", "scope": "user"}],
                               user_text="I never use tabs for indentation") == []
    store.add_memory("Prefers spaces over tabs", scope="user", source="auto", kind="preference", key="editor")
    assert store_auto_memories(store, [{"text": claim, "kind": "preference", "scope": "user"}]) == []
    assert "ambiguous automatic-memory correction" in caplog.text
    assert [row["content"] for row in store.list_memories()] == ["Prefers spaces over tabs"]


def test_d4_in_memory_writes_serialize_between_threads():
    store = Store(":memory:")
    entered, release, second_started, second_done = (threading.Event() for _ in range(4))
    errors = []

    def first_write():
        try:
            def hold(conn):
                conn.execute("INSERT INTO conversations VALUES (?,?,?,?,?)",
                             ("first", "first", "chat", "2025-01-01", "2025-01-01"))
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("test did not release first write")
            store._transaction(hold)
        except Exception as exc:  # reported after joining for a useful assertion
            errors.append(exc)

    def second_write():
        try:
            second_started.set()
            store.create_conversation("second")
        except Exception as exc:
            errors.append(exc)
        finally:
            second_done.set()

    first = threading.Thread(target=first_write)
    second = threading.Thread(target=second_write)
    first.start()
    assert entered.wait(2)
    second.start()
    assert second_started.wait(2)
    assert not second_done.wait(0.05)
    release.set()
    first.join(3)
    second.join(3)

    assert not first.is_alive() and not second.is_alive()
    assert not errors
    assert {row["title"] for row in store.list_conversations()} == {"first", "second"}


def test_d5_typed_recall_falls_back_to_like_when_fts_fails(tmp_path):
    store = Store(tmp_path / "memory.sqlite3")
    store.add_memory("Prefers dark mode", scope="user", kind="preference", key="theme")
    with store._connection() as conn:
        conn.execute("DROP TABLE memories_fts")
    store._fts = True

    result = store.prompt_memories("dark")
    assert [row["content"] for row in result["memories"]] == ["Prefers dark mode"]


def test_d6_prompt_recall_prefers_newer_equal_matches(tmp_path):
    store = Store(tmp_path / "memory.sqlite3")
    older = store.add_memory("Deploys with alpha", scope="user", kind="preference", key="old-choice")
    newer = store.add_memory("Deploys with beta", scope="user", kind="preference", key="new-choice")
    with store._connection() as conn:
        conn.execute("UPDATE memories SET created_at='2020-01-01T00:00:00Z' WHERE id=?", (older["id"],))
        conn.execute("UPDATE memories SET created_at='2025-01-01T00:00:00Z' WHERE id=?", (newer["id"],))

    result = store.prompt_memories("deploys", limit=1)
    assert [row["id"] for row in result["memories"]] == [newer["id"]]


def test_d6_prompt_recall_casefolds_unicode_query_terms(tmp_path):
    store = Store(tmp_path / "unicode.sqlite3")
    store.add_memory("Prefers the German spelling", scope="user", kind="preference", key="Straße")

    result = store.prompt_memories("Straße")
    assert [row["key"] for row in result["memories"]] == ["Straße"]
