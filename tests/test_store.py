import threading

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
