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
