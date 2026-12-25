"""What Hermes met in its second try at using Horizon: stalls during runs, and two unclear answers."""

import gc
import os
import signal
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.store import Store


def _wal(store):
    return Path(store.path + "-wal")


def _run(store):
    return store.create_run(store.create_conversation("Work")["id"], "m")["id"]


def test_the_log_is_not_emptied_after_every_write(tmp_path):
    store = Store(tmp_path / "h.sqlite3")
    run = _run(store)
    before = _wal(store).stat().st_size
    store.add_event(run, "note", {"text": "x" * 5_000})
    assert _wal(store).stat().st_size > before


def test_the_log_can_still_be_emptied_and_does_not_keep_growing(tmp_path):
    store = Store(tmp_path / "h.sqlite3")
    run = _run(store)
    assert not store._keeper.in_transaction
    for _ in range(1_500):
        store.add_event(run, "note", {"text": "x" * 8_000})
    assert _wal(store).stat().st_size < 8_000_000  # About 12 MB was written.
    with sqlite3.connect(store.path) as other:
        assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0  # Nothing holds it up.
    other.close()
    assert _wal(store).stat().st_size == 0


def test_the_open_connection_goes_with_the_store(tmp_path):
    store = Store(tmp_path / "h.sqlite3")
    wal = _wal(store)
    _run(store)
    del store
    gc.collect()
    assert not wal.exists()


def test_a_backup_and_a_second_store_work_while_one_is_open(tmp_path):
    store = Store(tmp_path / "h.sqlite3")
    run = _run(store)
    second = Store(store.path)
    second.add_event(run, "note", {"from": "second"})
    store.add_event(run, "note", {"from": "first"})
    source, copy = sqlite3.connect(store.path), sqlite3.connect(tmp_path / "copy.sqlite3")
    source.backup(copy)
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert copy.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    source.close(), copy.close()


def test_nothing_is_lost_when_horizon_is_killed(tmp_path):
    path = tmp_path / "h.sqlite3"
    script = ("import os, signal, sys\nfrom horizon.store import Store\nstore = Store(sys.argv[1])\n"
              "run = store.create_run(store.create_conversation('Work')['id'], 'm')['id']\n"
              "for n in range(50): store.add_event(run, 'note', {'n': n})\n"
              "os.kill(os.getpid(), signal.SIGKILL)\n")
    done = subprocess.run([sys.executable, "-c", script, str(path)], cwd=Path(__file__).parents[1],
                          env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])}, timeout=60)
    assert done.returncode == -signal.SIGKILL
    store = Store(path)
    with store._connection() as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 50


def test_stopping_the_server_leaves_one_complete_file(tmp_path):
    path = tmp_path / "h.sqlite3"
    app = create_app(db_path=path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.post("/api/conversations", json={"title": "Kept"})
        assert Path(f"{path}-wal").exists()
    assert not Path(f"{path}-wal").exists()
    copy = tmp_path / "copy.sqlite3"
    copy.write_bytes(path.read_bytes())
    assert [item["title"] for item in Store(copy).list_conversations()] == ["Kept"]
    assert app.state.store.create_conversation("Still works")


def test_a_database_without_the_log_works_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(Store, "_use_write_ahead_log", lambda self, conn: None)
    store = Store(tmp_path / "h.sqlite3")
    assert store._keeper is None
    assert store.add_event(_run(store), "note", {})


def test_a_thread_says_whether_it_is_archived(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "h.sqlite3"), base_url="http://127.0.0.1") as client:
        path = f"/api/conversations/{client.post('/api/conversations', json={}).json()['conversation']['id']}"
        for archived in (False, True, False):
            assert client.patch(path, json={"archived": archived}).status_code == 200
            assert client.get(path).json()["archived"] is archived
            assert client.get(path, params={"message_limit": 5}).json()["archived"] is archived


def test_a_step_without_separate_output_says_where_to_look(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "h.sqlite3"), base_url="http://127.0.0.1") as client:
        answer = client.get(f"/api/runs/{uuid.uuid4()}/artifacts/{uuid.uuid4()}")
        assert answer.status_code == 404
        assert "horizon run show" in answer.json()["detail"]
