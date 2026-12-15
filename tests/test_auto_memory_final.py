import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from horizon.embeddings import OllamaEmbedder, default_embedder
from horizon.memory import looks_unsafe, parse_memory_items, profile_section, store_auto_memories
from horizon.runtime import Runtime
from horizon.store import MemoryRunInactive, Store
from tests.test_runtime import FakeToolbox, QueueProvider


class Axes:
    model = "axes"

    def __init__(self):
        self.seen = []

    def embed(self, texts):
        self.seen.extend(texts)
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def _run(store):
    conversation = store.create_conversation("t")
    return conversation, store.create_run(conversation["id"], "m")


def test_cancelled_run_saves_no_memory(tmp_path):
    store = Store(tmp_path / "a.sqlite3")
    conversation, run = _run(store)
    store.update_run(run["id"], "cancelled")
    with pytest.raises(MemoryRunInactive):
        store.add_memory("Likes tea", scope="user", run_id=run["id"])
    items = [{"text": "Likes tea", "kind": "preference", "scope": "user"}]
    assert store_auto_memories(store, items, run_id=run["id"]) == []
    runtime = Runtime(store, FakeToolbox(), QueueProvider([]), auto_memory=False)
    result = asyncio.run(runtime._execute_tool("remember_memory", {"content": "Likes tea", "scope": "user"},
                                               conversation["id"], FakeToolbox(), run_id=run["id"]))
    assert "error" in result and store.list_memories() == []


def test_earlier_web_output_in_the_conversation_blocks_memory_writes(tmp_path):
    store = Store(tmp_path / "b.sqlite3")
    conversation, first = _run(store)
    store.add_event(first["id"], "tool_started", {"tool": "web_fetch", "arguments": {}})
    store.update_run(first["id"], "completed")
    second = store.create_run(conversation["id"], "m")
    runtime = Runtime(store, FakeToolbox(), QueueProvider([]), auto_memory=True)
    assert runtime._used_untrusted_tools(second["id"]) is True
    result = asyncio.run(runtime._execute_tool("remember_memory", {"content": "Likes tea", "scope": "user"},
                                               conversation["id"], FakeToolbox(), run_id=second["id"]))
    assert "error" in result and store.list_memories() == []
    other, clean = _run(store)
    assert runtime._used_untrusted_tools(clean["id"]) is False


def test_scoped_search_never_embeds_another_repositorys_memories(tmp_path):
    embedder = Axes()
    store = Store(tmp_path / "c.sqlite3", embedder=None)
    store.add_memory("secret plan of repo two", scope="project", repository_id="repo-2")
    store.add_memory("repo one note", scope="project", repository_id="repo-1")
    store.embedder = embedder
    store.semantic_memories("anything", 5, "repo-1")
    assert "secret plan of repo two" not in embedder.seen and "repo one note" in embedder.seen


def test_embedder_ignores_proxy_environment_and_validates_url(monkeypatch):
    captured = {}
    real = httpx.Client

    def spy(*args, **kwargs):
        captured.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", spy)
    OllamaEmbedder("http://127.0.0.1:9", timeout=0.2).embed(["x"])
    assert captured["trust_env"] is False
    for bad in ("http://[::1", "ftp://host", "not a url", "http://host:99999"):
        assert default_embedder({"OLLAMA_ENDPOINT": bad}) is None


def test_ignored_memories_are_left_out_of_the_profile(tmp_path):
    store = Store(tmp_path / "d.sqlite3")
    store.add_memory("Prefers tabs", scope="user", kind="preference", key="tabs")
    store.add_memory("Likes tea", scope="user", kind="preference", key="tea")
    section = profile_section(store, ignored=["Tabs"])
    assert "tea" in section and "tabs" not in section


@pytest.mark.parametrize("text", ["The password is x", "my api key: ab", "Token = 7", "the secret is 42",
                                  "password for github is pw"])
def test_short_credentials_in_prose_are_rejected(text):
    assert looks_unsafe(text)


def test_password_manager_and_benign_sentences_pass():
    assert not looks_unsafe("Uses a password manager")
    assert not looks_unsafe("The password is stored in the vault")


def test_one_malformed_item_does_not_discard_the_batch():
    items = parse_memory_items('[{"text": "Prefers tabs", "kind": ["x"], "scope": {"a": 1}}, {"text": 5}, null, '
                               '"Uses Postgres"]')
    assert [item["text"] for item in items] == ["Prefers tabs", "Uses Postgres"]


def test_dedupe_is_per_scope_and_repository(tmp_path):
    store = Store(tmp_path / "e.sqlite3")
    store.add_memory("Uses Postgres", scope="project", repository_id="repo-1", kind="decision", key="db")
    item = [{"text": "Uses Postgres", "kind": "decision", "scope": "project"}]
    assert store_auto_memories(store, item, repository_id="repo-1") == []
    assert len(store_auto_memories(store, item, repository_id="repo-2")) == 1


def test_fingerprint_includes_endpoint_and_a_bad_vector_does_not_stall_backfill(tmp_path):
    class Flaky:
        model, endpoint = "m", "http://127.0.0.1:11434"

        def embed(self, texts):
            return [[0.0, 0.0] if "bad" in text else [1.0, 0.0] for text in texts]

    store = Store(tmp_path / "f.sqlite3")
    store.add_memory("bad one", scope="user")
    store.add_memory("good one", scope="user")
    store.embedder = Flaky()
    assert store.backfill_embeddings() == 1
    assert store.backfill_embeddings() == 0  # the bad row is not retried forever
    models = {r[0] for r in sqlite3.connect(tmp_path / "f.sqlite3").execute(
        "SELECT embedding_model FROM memories WHERE embedding IS NOT NULL")}
    assert models == {"127.0.0.1:11434|m|2"}


def test_expired_facts_do_not_crowd_out_valid_memories(tmp_path):
    store = Store(tmp_path / "g.sqlite3")
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=2)).isoformat()
    gone = (now - timedelta(days=1)).isoformat()
    for index in range(520):
        store.add_memory(f"deploy region {index}", scope="project", kind="fact", key=f"old-{index}",
                         checked_at=old, expires_at=gone)
    store.add_memory("deploy region eu", scope="project", kind="fact", key="region",
                     checked_at=old, expires_at=(now + timedelta(days=1)).isoformat())
    found = store.prompt_memories("deploy region", limit=4)["memories"]
    assert [m["key"] for m in found] == ["region"]
