import asyncio
import json
import sqlite3

from horizon.embeddings import OllamaEmbedder, default_embedder
from horizon.memory import parse_memory_items, profile_section
from horizon.runtime import Runtime
from horizon.store import Store
from tests.test_runtime import FakeToolbox, MemoryStore, QueueProvider, assistant


class FakeEmbedder:
    """Maps words to concept axes so 'car' and 'automobile' are close without sharing a token."""
    CONCEPTS = [("car", "automobile", "vehicle"), ("tea", "beverage"), ("python", "snake")]

    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0

    def embed(self, texts):
        self.calls += 1
        if self.fail:
            raise RuntimeError("down")
        vectors = []
        for text in texts:
            words = text.lower().split()
            hits = [1.0 * any(w in group for w in words) for group in self.CONCEPTS]
            vectors.append(hits + [0.0 if any(hits) else 1.0])
        return vectors


def test_migration_adds_embedding_column_to_existing_db(tmp_path):
    path = tmp_path / "old.sqlite3"
    Store(path).add_memory("legacy note about tea")
    conn = sqlite3.connect(path)
    conn.executescript("ALTER TABLE memories DROP COLUMN embedding;")
    conn.commit()
    conn.close()
    store = Store(path, embedder=FakeEmbedder())
    columns = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(memories)")}
    assert "embedding" in columns
    assert store.list_memories()[0]["content"] == "legacy note about tea"
    assert "embedding" not in store.list_memories()[0]
    assert store.backfill_embeddings() == 1
    assert store.backfill_embeddings() == 0


def test_embed_on_insert_and_fallback_when_embedder_errors(tmp_path):
    store = Store(tmp_path / "a.sqlite3", embedder=FakeEmbedder())
    store.add_memory("likes tea")
    blob = sqlite3.connect(tmp_path / "a.sqlite3").execute("SELECT embedding FROM memories").fetchone()[0]
    assert blob and len(blob) == 16
    broken = Store(tmp_path / "b.sqlite3", embedder=FakeEmbedder(fail=True))
    broken.add_memory("likes tea")  # does not raise
    assert [m["content"] for m in broken.search_memories("tea")] == ["likes tea"]
    assert sqlite3.connect(tmp_path / "b.sqlite3").execute("SELECT embedding FROM memories").fetchone()[0] is None


def test_hybrid_search_finds_semantic_match_fts_misses(tmp_path):
    store = Store(tmp_path / "c.sqlite3", embedder=FakeEmbedder())
    store.add_memory("User drives an automobile to work")
    store.add_memory("User dislikes spreadsheets")
    plain = Store(tmp_path / "d.sqlite3")
    plain.add_memory("User drives an automobile to work")
    assert plain.search_memories("car") == []
    assert [m["content"] for m in store.search_memories("car")] == ["User drives an automobile to work"]


def test_ollama_embedder_disabled_and_unreachable():
    assert default_embedder({"HORIZON_EMBED": "0"}) is None
    assert default_embedder({"HORIZON_EMBED_MODEL": "m"}).model == "m"
    assert OllamaEmbedder("http://127.0.0.1:9", timeout=0.2).embed(["x"]) is None


def test_parse_messy_output():
    text = 'Sure! <think>[1]</think> Here you go:\n```json\n[{"text": "Prefers tabs", "kind": "preference"}, "Uses Postgres", 5, {"text": "' + "x" * 400 + '"}]\n``` hope that helps [ok]'
    items = parse_memory_items(text)
    assert [i["text"][:12] for i in items][:2] == ["Prefers tabs", "Uses Postgre"]
    assert items[0]["kind"] == "preference" and items[0]["scope"] == "user"
    assert all(len(i["text"]) <= 300 for i in items)
    assert parse_memory_items("nothing") == [] and parse_memory_items(None) == []
    assert len(parse_memory_items(json.dumps([f"fact number {n}" for n in range(9)]))) == 5


class AutoStore(MemoryStore):
    def add_memory(self, content, scope="project", source="user", repository_id=None, kind="note", key=None,
                   repo_revision=None, run_id=None, run_statuses=None, embedding=None):
        memory = {"id": f"m{len(self.memories) + 1}", "content": content, "scope": scope, "source": source,
                  "kind": kind, "key": key}
        self.memories.append(memory)
        return memory

    def list_memories(self):
        return list(self.memories)


def run_chat(store, replies, content="I always use tabs. My password is hunter2", **kw):
    provider = QueueProvider(replies)
    runtime = Runtime(store, FakeToolbox(), provider, auto_memory=True, **kw)

    async def go():
        run = runtime.start("c1", content)
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        await runtime.wait_auto_memory()
        return run

    return provider, runtime, asyncio.run(go())


def test_extraction_stores_dedupes_and_redacts():
    store = AutoStore()
    store.add_memory("Prefers tabs over spaces", source="user", scope="user")  # dedupe is per scope
    reply = assistant('[{"text":"Prefers tabs over spaces","kind":"preference"},'
                      '{"text":"Prefers  TABS over spaces!"},'
                      '{"text":"api_key=sk-abcdefghijklmnopqrstuvwxyz123456"},'
                      '{"text":"Project deploys to Fly.io","kind":"decision","scope":"user"}]')
    provider, runtime, run = run_chat(store, [assistant("ok"), reply],
                                      content="I always use tabs. My password is hunter2. The project deploys to Fly.io")
    assert store.runs_by_id[run["id"]]["status"] == "completed"
    auto = [m for m in store.memories if m["source"] == "auto"]
    assert [m["content"] for m in auto] == ["Project deploys to Fly.io"]
    assert auto[0]["kind"] == "decision" and auto[0]["key"].startswith("auto-")
    assert len(provider.requests) == 2


def test_extraction_prompt_redacts_secrets():
    store = AutoStore()
    provider = QueueProvider([assistant("ok"), assistant("[]")])
    runtime = Runtime(store, FakeToolbox(), provider, auto_memory=True)

    async def go():
        run = runtime.start("c1", "use token ghp_abcdefghijklmnopqrstuvwxyz0123456789 please")
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        await runtime.wait_auto_memory()

    asyncio.run(go())
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in json.dumps(provider.requests[1][0])


def test_disabled_makes_no_extra_call():
    provider = QueueProvider([assistant("ok")])
    runtime = Runtime(AutoStore(), FakeToolbox(), provider, auto_memory=False)

    async def go():
        run = runtime.start("c1", "hi")
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        await runtime.wait_auto_memory()

    asyncio.run(go())
    assert len(provider.requests) == 1


def test_env_disables_by_default_in_tests():
    assert Runtime(AutoStore(), FakeToolbox(), QueueProvider([])).auto_memory is False


def test_provider_error_does_not_fail_run():
    store = AutoStore()
    _, _, run = run_chat(store, [assistant("ok"), RuntimeError("boom")])
    assert store.runs_by_id[run["id"]]["status"] == "completed"
    assert store.memories == []


def test_evaluation_attempts_disable_auto_memory():
    import inspect
    from horizon import evaluation
    assert "auto_memory=False" in inspect.getsource(evaluation._attempt)


def test_profile_section_content_and_cap(tmp_path):
    store = Store(tmp_path / "p.sqlite3")
    assert profile_section(store) == ""
    store.add_memory("Name is Sam", scope="user")
    store.add_memory("Prefers tabs", scope="user", kind="preference", key="tabs")
    store.add_memory("Project only", scope="project")
    text = profile_section(store)
    assert "About the user" in text and "- Prefers tabs" in text and "- Name is Sam" in text
    assert "Project only" not in text
    assert text.index("Prefers tabs") < text.index("Name is Sam")  # newest first
    for n in range(40):
        store.add_memory(f"Long preference number {n} " + "word " * 30, scope="user")
    capped = profile_section(store)
    assert len(capped.split("\n", 2)[2]) <= 600
