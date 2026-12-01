"""SQLite persistence for Horizon conversations, runs, events, and memories."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SKILLS_DEFINITION = """(
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL, description TEXT NOT NULL, instructions TEXT NOT NULL,
    evidence_episode_id TEXT UNIQUE REFERENCES episodes(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'paused')),
    success_count INTEGER NOT NULL DEFAULT 0 CHECK (success_count >= 0),
    failure_count INTEGER NOT NULL DEFAULT 0 CHECK (failure_count >= 0),
    last_used_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)"""
MEMORY_STOP_WORDS = set("a an and are can could did do does for from how i in is it me of on or please should that the to was what when where which who will with would you your".split())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    """Small thread-safe SQLite store; each operation owns its connection."""

    def __init__(self, path: str | Path):
        self.path = str(Path(path).expanduser()) if str(path) != ":memory:" else ":memory:"
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._fts = False
        self._skills_fts = False
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None, uri=self._uri)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    @contextmanager
    def _connection(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize(self) -> None:
        # A shared-cache URI keeps the conventional in-memory mode alive across
        # the per-operation connections used below.
        if self.path == ":memory:":
            self.path = f"file:horizon-{uuid.uuid4()}?mode=memory&cache=shared"
            self._uri = True
            self._keeper = sqlite3.connect(self.path, uri=True, isolation_level=None)
        else:
            self._uri = self.path.startswith("file:")
            self._keeper = None
        conn = self._connect()
        try:
            conn.executescript(f"""
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, mode TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL, content TEXT NOT NULL, agent TEXT, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_conversation_idx ON messages(conversation_id, created_at, id);
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    model TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
                    error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS runs_conversation_idx ON runs(conversation_id, created_at, id);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_run_idx ON events(run_id, id);
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, content TEXT NOT NULL, scope TEXT NOT NULL,
                    source TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory_projects (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    repository_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS episodes (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL UNIQUE REFERENCES runs(id) ON DELETE CASCADE,
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    goal TEXT NOT NULL, result TEXT NOT NULL,
                    outcome TEXT NOT NULL DEFAULT 'unrated'
                        CHECK (outcome IN ('unrated', 'succeeded', 'failed')),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS episodes_created_idx ON episodes(created_at DESC, id);
                CREATE TABLE IF NOT EXISTS skills {SKILLS_DEFINITION};
                CREATE INDEX IF NOT EXISTS skills_status_idx ON skills(status, created_at DESC, id);
            """)
            if any(row["name"] == "evidence_episode_id" and row["notnull"]
                   for row in conn.execute("PRAGMA table_info(skills)")):
                conn.executescript(f"""
                    BEGIN IMMEDIATE;
                    DROP TABLE IF EXISTS skills_fts;
                    CREATE TABLE skills_next {SKILLS_DEFINITION};
                    INSERT INTO skills_next SELECT * FROM skills;
                    DROP TABLE skills;
                    ALTER TABLE skills_next RENAME TO skills;
                    CREATE INDEX skills_status_idx ON skills(status, created_at DESC, id);
                    COMMIT;
                """)
            try:
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(content, content='memories', content_rowid='rowid')")
                conn.executescript("""
                    CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                        INSERT INTO memories_fts(rowid, content) VALUES (new.rowid, new.content);
                    END;
                    CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                        INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.rowid, old.content);
                    END;
                    CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content ON memories BEGIN
                        INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.rowid, old.content);
                        INSERT INTO memories_fts(rowid, content) VALUES (new.rowid, new.content);
                    END;
                """)
                self._fts = True
            except sqlite3.OperationalError:
                # Keep storage usable on SQLite builds without FTS5.
                self._fts = False
            try:
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS skills_fts USING fts5(title, description, instructions, content='skills', content_rowid='rowid')")
                conn.executescript("""
                    CREATE TRIGGER IF NOT EXISTS skills_ai AFTER INSERT ON skills BEGIN
                        INSERT INTO skills_fts(rowid, title, description, instructions)
                        VALUES (new.rowid, new.title, new.description, new.instructions);
                    END;
                    CREATE TRIGGER IF NOT EXISTS skills_ad AFTER DELETE ON skills BEGIN
                        INSERT INTO skills_fts(skills_fts, rowid, title, description, instructions)
                        VALUES ('delete', old.rowid, old.title, old.description, old.instructions);
                    END;
                    CREATE TRIGGER IF NOT EXISTS skills_au AFTER UPDATE OF title, description, instructions ON skills BEGIN
                        INSERT INTO skills_fts(skills_fts, rowid, title, description, instructions)
                        VALUES ('delete', old.rowid, old.title, old.description, old.instructions);
                        INSERT INTO skills_fts(rowid, title, description, instructions)
                        VALUES (new.rowid, new.title, new.description, new.instructions);
                    END;
                """)
                # External-content FTS tables need an initial index if a prior
                # partial migration left skill rows behind.
                conn.execute("INSERT INTO skills_fts(skills_fts) VALUES ('rebuild')")
                self._skills_fts = True
            except sqlite3.OperationalError:
                self._skills_fts = False
        finally:
            conn.close()

    def _transaction(self, fn):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = fn(conn)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def create_conversation(self, title: str = "New conversation", mode: str = "chat") -> dict[str, Any]:
        now, ident = _now(), str(uuid.uuid4())
        item = {"id": ident, "title": title, "mode": mode, "created_at": now, "updated_at": now}
        self._transaction(lambda c: c.execute("INSERT INTO conversations VALUES (?, ?, ?, ?, ?)", tuple(item.values())))
        return item

    def list_conversations(self) -> list[dict[str, Any]]:
        with self._connection() as c:
            return [dict(r) for r in c.execute("SELECT * FROM conversations ORDER BY updated_at DESC, id")]

    def get_conversation(self, id: str) -> dict[str, Any] | None:
        with self._connection() as c:
            return self._dict(c.execute("SELECT * FROM conversations WHERE id = ?", (id,)).fetchone())

    def set_conversation_title_if_default(self, id: str, title: str) -> dict[str, Any] | None:
        now = _now()
        def update(c):
            c.execute("UPDATE conversations SET title = ?, updated_at = ? WHERE id = ? AND title = 'New conversation'", (title, now, id))
            return self._dict(c.execute("SELECT * FROM conversations WHERE id = ?", (id,)).fetchone())
        return self._transaction(update)

    def add_message(self, conversation_id: str, role: str, content: str, agent: str | None = None) -> dict[str, Any] | None:
        now, ident = _now(), str(uuid.uuid4())
        item = {"id": ident, "conversation_id": conversation_id, "role": role, "content": content, "agent": agent, "created_at": now}
        def insert(c):
            if not c.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)).fetchone():
                return None
            c.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)", tuple(item.values()))
            c.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
            return item
        return self._transaction(insert)

    def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._connection() as c:
            return [dict(r) for r in c.execute("SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at, rowid", (conversation_id,))]

    def create_run(self, conversation_id: str, model: str, mode: str = "chat") -> dict[str, Any] | None:
        now, ident = _now(), str(uuid.uuid4())
        item = {"id": ident, "conversation_id": conversation_id, "model": model, "mode": mode, "status": "running", "error": None, "created_at": now, "updated_at": now}
        def insert(c):
            if not c.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)).fetchone():
                return None
            c.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", tuple(item.values()))
            return item
        return self._transaction(insert)

    def update_run(self, id: str, status: str, error: str | None = None) -> dict[str, Any] | None:
        now = _now()
        def update(c):
            cur = c.execute("UPDATE runs SET status = ?, error = ?, updated_at = ? WHERE id = ?", (status, error, now, id))
            return self._dict(c.execute("SELECT * FROM runs WHERE id = ?", (id,)).fetchone()) if cur.rowcount else None
        return self._transaction(update)

    def runs(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._connection() as c:
            return [dict(r) for r in c.execute("SELECT * FROM runs WHERE conversation_id = ? ORDER BY created_at, id", (conversation_id,))]

    def get_run(self, id: str) -> dict[str, Any] | None:
        with self._connection() as c:
            return self._dict(c.execute("SELECT * FROM runs WHERE id = ?", (id,)).fetchone())

    def interrupt_running_runs(self) -> int:
        """Interrupt orphan runs and append their terminal events atomically."""
        now = _now()

        def interrupt(conn):
            run_ids = [row["id"] for row in conn.execute("SELECT id FROM runs WHERE status = 'running'")]
            data = json.dumps({"status": "interrupted", "error": "Process restarted"}, separators=(",", ":"))
            for run_id in run_ids:
                conn.execute(
                    "UPDATE runs SET status = 'interrupted', error = 'Process restarted', updated_at = ? WHERE id = ? AND status = 'running'",
                    (now, run_id),
                )
                conn.execute(
                    "INSERT INTO events(run_id, kind, data, created_at) VALUES (?, 'run_failed', ?, ?)",
                    (run_id, data, now),
                )
            return len(run_ids)

        return self._transaction(interrupt)

    def add_event(self, run_id: str, kind: str, data: Any) -> dict[str, Any] | None:
        now, encoded = _now(), json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        def insert(c):
            if not c.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone():
                return None
            cur = c.execute("INSERT INTO events(run_id, kind, data, created_at) VALUES (?, ?, ?, ?)", (run_id, kind, encoded, now))
            return {"id": cur.lastrowid, "run_id": run_id, "kind": kind, "data": json.loads(encoded), "created_at": now}
        return self._transaction(insert)

    def events(self, run_id: str, after: int = 0) -> list[dict[str, Any]]:
        with self._connection() as c:
            rows = c.execute("SELECT * FROM events WHERE run_id = ? AND id > ? ORDER BY id", (run_id, after))
            return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    def add_memory(self, content: str, scope: str = "project", source: str = "user",
                   repository_id: str | None = None) -> dict[str, Any]:
        now, ident = _now(), str(uuid.uuid4())
        item = {"id": ident, "content": content, "scope": scope, "source": source, "created_at": now, "updated_at": now}
        def add(conn):
            conn.execute("INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?)", tuple(item.values()))
            if repository_id:
                conn.execute("INSERT INTO memory_projects VALUES (?,?)", (ident, repository_id))
        self._transaction(add)
        return {**item, "repository_id": repository_id} if repository_id else item

    def list_memories(self) -> list[dict[str, Any]]:
        with self._connection() as c:
            return [dict(r) for r in c.execute("SELECT m.*,p.repository_id FROM memories m LEFT JOIN "
                                                "memory_projects p ON p.memory_id=m.id ORDER BY m.created_at,m.id")]

    def search_memories(self, query: str, limit: int = 5, repository_id: str | None = None) -> list[dict[str, Any]]:
        limit = max(0, min(int(limit), 100))
        if not query.strip() or limit == 0:
            return []
        terms = dict.fromkeys(term.lower() for term in re.findall(r"[\w]+", query) if len(term) > 1)
        meaningful = [term for term in terms if term not in MEMORY_STOP_WORDS][:24]
        if not meaningful:
            return []
        scope = "(m.scope='user' OR coalesce(p.repository_id,'')=?)"
        join = " LEFT JOIN memory_projects p ON p.memory_id=m.id "
        with self._connection() as c:
            if self._fts:
                expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in meaningful)
                try:
                    rows = c.execute("SELECT m.*,p.repository_id FROM memories_fts f JOIN memories m ON m.rowid=f.rowid"
                                     + join + "WHERE memories_fts MATCH ? AND " + scope
                                     + " ORDER BY bm25(memories_fts),m.created_at DESC LIMIT ?",
                                     (expression, repository_id or "", limit))
                    return [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass
            matches = " OR ".join("m.content LIKE ? ESCAPE '\\'" for _ in meaningful)
            needles = ["%" + term.replace("_", "\\_") + "%" for term in meaningful]
            return [dict(r) for r in c.execute("SELECT m.*,p.repository_id FROM memories m" + join
                        + "WHERE " + scope + " AND (" + matches + ") ORDER BY m.created_at DESC LIMIT ?",
                        (repository_id or "", *needles, limit))]

    def update_memory(self, id: str, content: str) -> dict[str, Any] | None:
        now = _now()
        def update(c):
            cur = c.execute("UPDATE memories SET content = ?, updated_at = ? WHERE id = ?", (content, now, id))
            return self._dict(c.execute("SELECT * FROM memories WHERE id = ?", (id,)).fetchone()) if cur.rowcount else None
        return self._transaction(update)

    def delete_memory(self, id: str) -> bool:
        return bool(self._transaction(lambda c: c.execute("DELETE FROM memories WHERE id = ?", (id,)).rowcount))

    def record_episode(self, run_id: str, conversation_id: str, goal: str, result: str) -> dict[str, Any] | None:
        """Save one completed-run learning record, returning the existing row on retries."""
        now, ident = _now(), str(uuid.uuid4())

        def record(conn):
            existing = conn.execute("SELECT * FROM episodes WHERE run_id = ?", (run_id,)).fetchone()
            if existing:
                return dict(existing)
            # Keep the run's actual conversation as the source of truth and
            # reject mismatched or missing references.
            run = conn.execute("SELECT conversation_id FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not run or run["conversation_id"] != conversation_id:
                return None
            conn.execute(
                "INSERT INTO episodes(id, run_id, conversation_id, goal, result, outcome, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'unrated', ?, ?)",
                (ident, run_id, conversation_id, str(goal), str(result), now, now),
            )
            return dict(conn.execute("SELECT * FROM episodes WHERE id = ?", (ident,)).fetchone())

        return self._transaction(record)

    def get_episode(self, id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            return self._dict(conn.execute("SELECT * FROM episodes WHERE id = ?", (id,)).fetchone())

    def get_episode_for_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            return self._dict(conn.execute("SELECT * FROM episodes WHERE run_id = ?", (run_id,)).fetchone())

    def list_episodes(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        limit = max(0, min(int(limit), 1000))
        offset = max(0, int(offset))
        with self._connection() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM episodes ORDER BY created_at DESC, id LIMIT ? OFFSET ?", (limit, offset)
            )]

    def count_episodes(self) -> int:
        with self._connection() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0])

    def set_episode_outcome(self, run_id: str, outcome: str) -> dict[str, Any] | None:
        return self.set_episode_outcome_and_record_skill_uses(run_id, outcome, ())

    def set_episode_outcome_and_record_skill_uses(
        self, run_id: str, outcome: str, skill_ids: list[str] | tuple[str, ...]
    ) -> dict[str, Any] | None:
        """Record first feedback and its skill accounting as one idempotent unit.

        Skill-use counters are incremented only when this call changes an
        episode from ``unrated`` to its first recorded outcome. Repeating that
        outcome is a no-op; attempting to replace it is a conflict.
        """
        if outcome not in ("succeeded", "failed"):
            raise ValueError("outcome must be 'succeeded' or 'failed'")
        now = _now()
        # A skill can be retrieved more than once during a run, but it should
        # only count once for that run's outcome.
        unique_skill_ids = list(dict.fromkeys(skill_ids))

        def update(conn):
            row = conn.execute("SELECT * FROM episodes WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                return None
            if row["outcome"] == outcome:
                return dict(row)
            if row["outcome"] != "unrated":
                raise ValueError("episode outcome has already been recorded")

            # Validate every selected skill before changing either the episode
            # or a counter, so a bad ID cannot leave partial accounting.
            for skill_id in unique_skill_ids:
                if not conn.execute("SELECT 1 FROM skills WHERE id = ?", (skill_id,)).fetchone():
                    raise ValueError(f"unknown skill: {skill_id}")

            conn.execute("UPDATE episodes SET outcome = ?, updated_at = ? WHERE run_id = ?", (outcome, now, run_id))
            counter = "success_count" if outcome == "succeeded" else "failure_count"
            for skill_id in unique_skill_ids:
                conn.execute(
                    f"UPDATE skills SET {counter} = {counter} + 1, last_used_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, skill_id),
                )
            return dict(conn.execute("SELECT * FROM episodes WHERE run_id = ?", (run_id,)).fetchone())

        return self._transaction(update)

    def create_skill(self, title: str, description: str, instructions: str,
                     evidence_episode_id: str | None = None) -> dict[str, Any] | None:
        now, ident = _now(), str(uuid.uuid4())

        def create(conn):
            existing = conn.execute("SELECT * FROM skills WHERE evidence_episode_id = ?", (evidence_episode_id,)).fetchone()
            if existing:
                return dict(existing)
            if evidence_episode_id and not conn.execute("SELECT 1 FROM episodes WHERE id = ?", (evidence_episode_id,)).fetchone():
                return None
            conn.execute(
                "INSERT INTO skills(id, title, description, instructions, evidence_episode_id, status, "
                "success_count, failure_count, last_used_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'draft', 0, 0, NULL, ?, ?)",
                (ident, str(title), str(description), str(instructions), evidence_episode_id, now, now),
            )
            return dict(conn.execute("SELECT * FROM skills WHERE id = ?", (ident,)).fetchone())

        return self._transaction(create)

    def get_skill(self, id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            return self._dict(conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone())

    def list_skills(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is not None and status not in ("draft", "active", "paused"):
            raise ValueError("status must be 'draft', 'active', or 'paused'")
        with self._connection() as conn:
            if status is None:
                rows = conn.execute("SELECT * FROM skills ORDER BY created_at DESC, id")
            else:
                rows = conn.execute("SELECT * FROM skills WHERE status = ? ORDER BY created_at DESC, id", (status,))
            return [dict(row) for row in rows]

    def update_skill(self, id: str, title: str | None = None, description: str | None = None,
                     instructions: str | None = None, status: str | None = None) -> dict[str, Any] | None:
        if status is not None and status not in ("draft", "active", "paused"):
            raise ValueError("status must be 'draft', 'active', or 'paused'")
        now = _now()
        fields = {"title": title, "description": description, "instructions": instructions, "status": status}

        def update(conn):
            if not conn.execute("SELECT 1 FROM skills WHERE id = ?", (id,)).fetchone():
                return None
            assignments, values = [], []
            for key, value in fields.items():
                if value is not None:
                    assignments.append(f"{key} = ?")
                    values.append(str(value) if key != "status" else value)
            if assignments:
                assignments.append("updated_at = ?")
                values.extend((now, id))
                conn.execute(f"UPDATE skills SET {', '.join(assignments)} WHERE id = ?", values)
            return dict(conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone())

        return self._transaction(update)

    def search_skills(self, query: str, status: str | None = "active", limit: int = 3) -> list[dict[str, Any]]:
        if status is not None and status not in ("draft", "active", "paused"):
            raise ValueError("status must be 'draft', 'active', or 'paused'")
        limit = max(0, min(int(limit), 100))
        terms = re.findall(r"[\w]+", query, flags=re.UNICODE)
        if not terms or limit == 0:
            return []
        expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms[:32])
        with self._connection() as conn:
            if self._skills_fts:
                try:
                    sql = (
                        "SELECT s.* FROM skills_fts f JOIN skills s ON s.rowid = f.rowid "
                        "WHERE skills_fts MATCH ?"
                    )
                    params: list[Any] = [expression]
                    if status is not None:
                        sql += " AND s.status = ?"
                        params.append(status)
                    sql += " ORDER BY bm25(skills_fts), s.created_at DESC, s.id LIMIT ?"
                    params.append(limit)
                    return [dict(row) for row in conn.execute(sql, params)]
                except sqlite3.OperationalError:
                    pass
            # Fallback for SQLite builds without FTS5. Terms are still treated
            # literally and values remain bound parameters.
            where = []
            params = []
            if status is not None:
                where.append("status = ?")
                params.append(status)
            text_match = " OR ".join("(title LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\' OR instructions LIKE ? ESCAPE '\\')" for _ in terms[:32])
            for term in terms[:32]:
                needle = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                params.extend((needle, needle, needle))
            where.append("(" + text_match + ")")
            sql = "SELECT * FROM skills WHERE " + " AND ".join(where) + " ORDER BY created_at DESC, id LIMIT ?"
            params.append(limit)
            return [dict(row) for row in conn.execute(sql, params)]

    def record_skill_use(self, skill_id: str, outcome: str) -> dict[str, Any] | None:
        if outcome not in ("succeeded", "failed"):
            raise ValueError("outcome must be 'succeeded' or 'failed'")
        now = _now()
        counter = "success_count" if outcome == "succeeded" else "failure_count"

        def record(conn):
            cur = conn.execute(
                f"UPDATE skills SET {counter} = {counter} + 1, last_used_at = ?, updated_at = ? WHERE id = ?",
                (now, now, skill_id),
            )
            return self._dict(conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()) if cur.rowcount else None

        return self._transaction(record)
