"""SQLite persistence for Horizon conversations, runs, events, and memories."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .embeddings import cosine, normalize, pack, unpack

SKILLS_DEFINITION = """(
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL, description TEXT NOT NULL, instructions TEXT NOT NULL,
    evidence_episode_id TEXT UNIQUE REFERENCES episodes(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'paused', 'rejected')),
    success_count INTEGER NOT NULL DEFAULT 0 CHECK (success_count >= 0),
    failure_count INTEGER NOT NULL DEFAULT 0 CHECK (failure_count >= 0),
    last_used_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    provenance TEXT, gate TEXT
)"""
SKILL_STATUSES = ("draft", "active", "paused", "rejected")


def skill_hash(skill: dict[str, Any]) -> str:
    """Fingerprint of what a skill tells the model: a gate decision is only valid for this exact text."""
    text = json.dumps([skill.get("title"), skill.get("description"), skill.get("instructions")], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def skill_gate_valid(skill: dict[str, Any]) -> bool:
    """Whether a skill's recorded gate allows it to reach the model in its current text.

    A gate record must be an "activated", "forced" or "legacy" decision for exactly this text (skill_hash).
    "legacy" is written by the migration for skills that were active or paused before the eval gate existed.
    A skill with no gate record, or a malformed or stale one, is never valid.
    """
    raw = skill.get("gate")
    if raw is None or raw == "":
        return False
    try:
        gate = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return False
    return isinstance(gate, dict) and gate.get("decision") in ("activated", "forced", "legacy") \
        and gate.get("skill_hash") == skill_hash(skill)


MEMORY_STOP_WORDS = set("a an and are can could did do does for from how i in is it me of on or please should that the to was what when where which who will with would you your".split())


MEMORY_RETENTION = timedelta(days=90)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _memory_cutoff(now: str) -> str:
    cutoff = datetime.fromisoformat(now.replace("Z", "+00:00")) - MEMORY_RETENTION
    return cutoff.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class MemoryRunInactive(Exception):
    """A memory write was refused because its run is no longer active."""


class MemoryPromotionUnavailable(Exception):
    """The memory behind a suggestion is no longer eligible for promotion."""


class Store:
    """Small thread-safe SQLite store; each operation owns its connection."""

    def __init__(self, path: str | Path, embedder: Any = None):
        # Optional object with embed(list[str]) -> list[vector] | None; failures degrade to keyword search.
        self.embedder = embedder
        self._embed_dim = 0
        self._backfill_failed: set[tuple[str, str]] = set()  # vectors that failed once; not retried this process
        self.path = str(Path(path).expanduser()) if str(path) != ":memory:" else ":memory:"
        self._memory_write_lock = threading.RLock() if self.path == ":memory:" else None
        self.owner_root = (Path(self.path).resolve().parent
                           if self.path != ":memory:" and not self.path.startswith("file:") else None)
        if self.path != ":memory:" and not self.path.startswith("file:"):
            self._secure_storage()
        self._fts = False
        self._skills_fts = False
        self._run_waiters_lock = threading.Lock()
        self._run_waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._initialize()
        if self.path != ":memory:" and not self.path.startswith("file:"):
            self._secure_storage()  # -wal/-shm now exist

    def _secure_storage(self) -> None:
        """Keep the state private: a directory Horizon creates (or a `.horizon` state directory) is 0700 and
        the database with its -wal/-shm files is 0600; looser existing modes are tightened."""
        database = Path(self.path)
        directory = database.parent
        created = not directory.exists()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            if created or directory.name == ".horizon":
                os.chmod(directory, 0o700)
            if not database.exists():
                os.close(os.open(database, os.O_CREAT | os.O_RDWR, 0o600))
            for suffix in ("", "-wal", "-shm"):
                path = Path(str(database) + suffix)
                if path.exists() and (path.stat().st_mode & 0o077):
                    os.chmod(path, 0o600)
        except OSError:
            pass  # Best effort on filesystems without POSIX modes.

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
                CREATE TABLE IF NOT EXISTS archived_conversations (
                    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS conversation_agents (
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    profile_name TEXT NOT NULL,
                    position INTEGER NOT NULL CHECK(position >= 0),
                    PRIMARY KEY(conversation_id, profile_name), UNIQUE(conversation_id, position)
                );
                CREATE TABLE IF NOT EXISTS conversation_context (
                    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
                    snapshot TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_history_summaries (
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    view TEXT NOT NULL,
                    through_id TEXT NOT NULL,
                    entries TEXT NOT NULL,
                    PRIMARY KEY (conversation_id, view)
                );
                CREATE TABLE IF NOT EXISTS conversation_project_context (
                    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    project_path TEXT NOT NULL, agents TEXT NOT NULL,
                    PRIMARY KEY (conversation_id, project_path)
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    role TEXT NOT NULL, content TEXT NOT NULL, agent TEXT, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_conversation_time_idx ON messages(conversation_id, created_at);
                DROP INDEX IF EXISTS messages_conversation_idx;
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    model TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
                    error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS runs_conversation_time_idx ON runs(conversation_id, created_at);
                DROP INDEX IF EXISTS runs_conversation_idx;
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_run_idx ON events(run_id, id);
                CREATE INDEX IF NOT EXISTS events_run_kind_idx ON events(run_id, kind);
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, content TEXT NOT NULL, scope TEXT NOT NULL,
                    source TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory_projects (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    repository_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory_sightings (
                    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                    conversation_id TEXT NOT NULL,
                    run_id TEXT,
                    seen_at TEXT NOT NULL,
                    PRIMARY KEY(memory_id, conversation_id)
                );
                CREATE INDEX IF NOT EXISTS memory_sightings_age ON memory_sightings(seen_at);
                CREATE TABLE IF NOT EXISTS suggestions (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('memory_md','improvement')),
                    text TEXT NOT NULL,
                    memory_id TEXT,
                    run_id TEXT,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','dismissed')),
                    created_at TEXT NOT NULL,
                    decided_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS suggestions_memory_once ON suggestions(kind, memory_id)
                    WHERE memory_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS suggestions_status ON suggestions(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS suggestions_dismissed_age ON suggestions(decided_at)
                    WHERE status='dismissed';
                CREATE TABLE IF NOT EXISTS pruned_memory_suggestions (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE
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
            # Add typed memory metadata in place so existing databases and rows
            # stay searchable. Existing rows deliberately remain legacy notes.
            memory_columns = {row["name"] for row in conn.execute("PRAGMA table_info(memories)")}
            for name, definition in (
                ("kind", "TEXT NOT NULL DEFAULT 'note'"),
                ("memory_key", "TEXT"),
                ("memory_key_norm", "TEXT"),
                ("checked_at", "TEXT"),
                ("expires_at", "TEXT"),
                ("repo_revision", "TEXT"),
                ("supersedes_id", "TEXT"),
                ("superseded_by", "TEXT"),
                ("embedding", "BLOB"),
                ("embedding_model", "TEXT"),
            ):
                if name not in memory_columns:
                    conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {definition}")
            for row in conn.execute("SELECT id,memory_key FROM memories WHERE memory_key IS NOT NULL AND memory_key_norm IS NULL"):
                conn.execute("UPDATE memories SET memory_key_norm=? WHERE id=?",
                             (row["memory_key"].strip().casefold(), row["id"]))
            conn.execute("CREATE INDEX IF NOT EXISTS memories_scope_key_idx ON memories(scope,kind,memory_key_norm)")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS verification_provenance (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    command_id TEXT NOT NULL, receipt_step_id TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK(outcome IN ('passed','failed'))
                );
                CREATE INDEX IF NOT EXISTS verification_provenance_command ON verification_provenance(command_id);
                CREATE TABLE IF NOT EXISTS verification_observations (
                    repository_id TEXT NOT NULL, command_id TEXT NOT NULL, revision TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    PRIMARY KEY(repository_id, command_id, revision)
                );
            """)
            # One write transaction for the schema read, the rebuild and the one-time legacy-gate migration, so
            # concurrent openers cannot each rebuild from a stale read and erase gate or provenance columns.
            conn.execute("BEGIN IMMEDIATE")
            try:
                skill_columns = list(conn.execute("PRAGMA table_info(skills)"))
                skill_sql = (conn.execute("SELECT sql FROM sqlite_master WHERE name = 'skills'").fetchone() or [""])[0] or ""
                if (any(row["name"] == "evidence_episode_id" and row["notnull"] for row in skill_columns)
                        or "'rejected'" not in skill_sql or "provenance" not in skill_sql):
                    # Rebuild once: older tables lack the 'rejected' status and the provenance/gate columns.
                    shared = ", ".join(row["name"] for row in skill_columns)  # every existing column
                    for statement in (
                            "DROP TABLE IF EXISTS skills_fts",
                            f"CREATE TABLE skills_next {SKILLS_DEFINITION}",
                            f"INSERT INTO skills_next({shared}) SELECT {shared} FROM skills",
                            "DROP TABLE skills",
                            "ALTER TABLE skills_next RENAME TO skills",
                            "CREATE INDEX skills_status_idx ON skills(status, created_at DESC, id)"):
                        conn.execute(statement)
                # Skills that were active or paused before the eval gate existed get an explicit "legacy" gate
                # record for their current text. This runs once (PRAGMA user_version 0 -> 1); afterwards a
                # skill with no gate record stays invalid instead of being approved on the next open.
                if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
                    for row in conn.execute(
                            "SELECT * FROM skills WHERE gate IS NULL AND status IN ('active','paused')").fetchall():
                        conn.execute("UPDATE skills SET gate = ? WHERE id = ? AND gate IS NULL",
                                     (json.dumps({"decision": "legacy", "skill_hash": skill_hash(dict(row)),
                                                  "reason": "active or paused before the eval gate existed"}),
                                      row["id"]))
                    conn.execute("PRAGMA user_version = 1")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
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
                conn.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')")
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
        with (self._memory_write_lock or nullcontext()):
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

    def conversation_context(self, conversation_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute("SELECT snapshot FROM conversation_context WHERE conversation_id=?",
                               (conversation_id,)).fetchone()
        return json.loads(row["snapshot"]) if row else None

    def freeze_conversation_context(self, conversation_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        """First capture wins, including an intentionally empty snapshot."""
        def insert(conn):
            conn.execute("INSERT INTO conversation_context VALUES (?, ?) ON CONFLICT(conversation_id) DO NOTHING",
                         (conversation_id, json.dumps(snapshot, ensure_ascii=False)))
            row = conn.execute("SELECT snapshot FROM conversation_context WHERE conversation_id=?",
                               (conversation_id,)).fetchone()
            return json.loads(row["snapshot"])
        return self._transaction(insert)

    def conversation_project_guidance(self, conversation_id: str, project_path: str) -> str | None:
        with self._connection() as conn:
            row = conn.execute("SELECT agents FROM conversation_project_context WHERE conversation_id=? AND project_path=?",
                               (conversation_id, project_path)).fetchone()
        return row["agents"] if row else None

    def freeze_conversation_project_guidance(self, conversation_id: str, project_path: str, agents: str) -> str:
        def insert(conn):
            conn.execute("INSERT INTO conversation_project_context VALUES (?, ?, ?) "
                         "ON CONFLICT(conversation_id, project_path) DO NOTHING", (conversation_id, project_path, agents))
            row = conn.execute("SELECT agents FROM conversation_project_context WHERE conversation_id=? AND project_path=?",
                               (conversation_id, project_path)).fetchone()
            return row["agents"]
        return self._transaction(insert)

    def create_conversation(self, title: str = "New conversation", mode: str = "chat",
                            agents=(), *, connection=None, reuse_empty: bool = False) -> dict[str, Any]:
        """Create a conversation and its ordered profile membership atomically.

        A caller-supplied connection is used as-is, so callers can include this
        insert in a larger transaction (for example, monitor deduplication).
        """
        agent_names = tuple(agents or ())
        if len(set(agent_names)) != len(agent_names):
            raise ValueError("Agent profiles must be unique")

        def insert(c):
            if agent_names:
                found = {row[0] for row in c.execute(
                    f"SELECT name FROM agent_profiles WHERE name IN ({','.join('?' for _ in agent_names)})",
                    agent_names)}
                missing = [name for name in agent_names if name not in found]
                if missing:
                    raise ValueError(f"Agent profile not found: {missing[0]}")
            if reuse_empty and title == "New conversation":
                archived = "AND NOT EXISTS (SELECT 1 FROM archived_conversations a WHERE a.conversation_id=c.id)"
                candidates = c.execute(
                    "SELECT c.id FROM conversations c WHERE c.title='New conversation' AND c.mode=? "
                    "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=c.id) "
                    "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.conversation_id=c.id) " + archived +
                    " ORDER BY c.updated_at DESC,c.id", (mode,)).fetchall()
                for candidate in candidates:
                    members = tuple(row[0] for row in c.execute(
                        "SELECT profile_name FROM conversation_agents WHERE conversation_id=? ORDER BY position",
                        (candidate[0],)))
                    if members == agent_names:
                        return self.get_conversation(candidate[0], connection=c)
            now, ident = _now(), str(uuid.uuid4())
            c.execute("INSERT INTO conversations VALUES (?, ?, ?, ?, ?)",
                      (ident, title, mode, now, now))
            c.executemany("INSERT INTO conversation_agents VALUES (?,?,?)",
                          ((ident, name, position) for position, name in enumerate(agent_names)))
            return self.get_conversation(ident, connection=c)

        if connection is not None:
            return insert(connection)
        return self._transaction(insert)

    def conversation_agents(self, conversation_id: str, *, connection=None) -> list[str]:
        with (nullcontext(connection) if connection is not None else self._connection()) as c:
            return [row[0] for row in c.execute(
                "SELECT profile_name FROM conversation_agents WHERE conversation_id=? ORDER BY position",
                (conversation_id,))]

    def _conversation_dict(self, row, connection) -> dict[str, Any] | None:
        item = self._dict(row)
        if item is not None:
            item["agents"] = self.conversation_agents(item["id"], connection=connection)
        return item

    def list_conversations(self) -> list[dict[str, Any]]:
        with self._connection() as c:
            return [self._conversation_dict(r, c) for r in c.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC, id")]

    def get_conversation(self, id: str, *, connection=None) -> dict[str, Any] | None:
        with (nullcontext(connection) if connection is not None else self._connection()) as c:
            return self._conversation_dict(c.execute("SELECT * FROM conversations WHERE id = ?", (id,)).fetchone(), c)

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

    def recent_auto_memory_messages(self, conversation_id: str, run_id: str, *,
                                    user_limit: int, assistant_limit: int) -> list[dict[str, str]] | None:
        """Bounded plain-text history before the current user message; None for an overtaken run."""
        with self._connection() as c:
            c.execute("BEGIN")  # Keep the latest-run check and the history window in one read snapshot.
            latest = self.latest_run(conversation_id, connection=c)
            if latest is None or latest["id"] != run_id or latest["status"] != "completed":
                return None
            anchor = c.execute("SELECT rowid FROM messages WHERE conversation_id=? AND role='user' "
                               "ORDER BY rowid DESC LIMIT 1", (conversation_id,)).fetchone()
            if anchor is None:
                return None
            rows = [row for role, limit in (("user", user_limit), ("assistant", assistant_limit))
                    for row in c.execute("SELECT rowid,role,content FROM messages "
                                         "WHERE conversation_id=? AND rowid<? AND role=? "
                                         "ORDER BY rowid DESC LIMIT ?", (conversation_id, anchor[0], role, limit))]
            return [{"role": row["role"], "content": row["content"]} for row in sorted(rows, key=lambda row: row[0])]

    def history_summary(self, conversation_id, view):
        with self._connection() as conn:
            row = conn.execute("SELECT through_id, entries FROM conversation_history_summaries "
                               "WHERE conversation_id=? AND view=?", (conversation_id, view)).fetchone()
        return {"through_id": row["through_id"], "entries": json.loads(row["entries"])} if row else None

    def checkpoint_history(self, conversation_id, view, previous_id, through_id, entries):
        """Publish only against the checkpoint used to build this summary."""
        def save(conn):
            if previous_id is None:
                conn.execute("INSERT INTO conversation_history_summaries VALUES (?,?,?,?) "
                             "ON CONFLICT(conversation_id, view) DO NOTHING",
                             (conversation_id, view, through_id, json.dumps(entries, ensure_ascii=False)))
            else:
                conn.execute("UPDATE conversation_history_summaries SET through_id=?, entries=? "
                             "WHERE conversation_id=? AND view=? AND through_id=?",
                             (through_id, json.dumps(entries, ensure_ascii=False), conversation_id, view, previous_id))
        self._transaction(save)

    _PERSONAL_CHAT = ("c.mode='chat' AND NOT EXISTS (SELECT 1 FROM archived_conversations a WHERE a.conversation_id=c.id) "
                      "AND NOT EXISTS (SELECT 1 FROM conversation_agents a WHERE a.conversation_id=c.id) "
                      "AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.conversation_id=c.id AND r.mode!='chat') "
                      "AND NOT EXISTS (SELECT 1 FROM messages x WHERE x.conversation_id=c.id AND x.agent IS NOT NULL)")

    @classmethod
    def _personal_chat(cls, conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='run_inputs' AND type='table'").fetchone():
            return cls._PERSONAL_CHAT
        return (cls._PERSONAL_CHAT + " AND NOT EXISTS (SELECT 1 FROM runs r JOIN run_inputs i ON i.run_id=r.id "
                "WHERE r.conversation_id=c.id AND (i.task_id IS NOT NULL OR "
                "json_extract(i.config,'$.agent_profile') IS NOT NULL OR "
                "json_extract(i.config,'$.bound_agent') IS NOT NULL OR "
                "json_array_length(i.config,'$.agent_profiles') > 0))")

    def allows_owner_history(self, conversation_id: str) -> bool:
        with self._connection() as conn:
            return conn.execute("SELECT 1 FROM conversations c WHERE c.id=? AND " + self._personal_chat(conn),
                                (conversation_id,)).fetchone() is not None

    def past_chat_boundary(self) -> int:
        with self._connection() as conn:
            return conn.execute("SELECT coalesce(max(rowid),0) FROM messages").fetchone()[0]

    def search_past_chats(self, query: str, *, scope: str, conversation_id: str, through_rowid: int,
                          limit: int = 5) -> list[dict[str, Any]]:
        """Search only user/assistant text in the explicitly authorized conversation or owner history."""
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 300:
            raise ValueError("query must contain 1 to 300 characters")
        if scope not in ("conversation", "user"):
            raise ValueError("scope must be conversation or user")
        if not isinstance(conversation_id, str) or not conversation_id:
            raise ValueError("conversation_id is required")
        limit = max(1, min(int(limit), 5))
        terms = list(dict.fromkeys(term for term in re.findall(r"[\w]+", query) if len(term) > 1))[:12]
        if not terms:
            return []
        clauses = " OR ".join("content LIKE ? ESCAPE '!'" for _ in terms)
        params: list[Any] = ["%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
                             for term in terms]
        sql = ("SELECT m.conversation_id,m.role,m.content,m.created_at "
               "FROM messages m JOIN conversations c ON c.id=m.conversation_id "
               "WHERE m.role IN ('user','assistant') AND m.rowid<=? "
               "AND NOT EXISTS (SELECT 1 FROM archived_conversations a WHERE a.conversation_id=c.id) "
               "AND (" + clauses + ")")
        params.insert(0, through_rowid)
        if scope == "conversation":
            sql += " AND m.conversation_id=?"
            params.append(conversation_id)
        with self._connection() as conn:
            if scope == "user":
                sql += " AND " + self._personal_chat(conn)
            rows = [dict(row) for row in conn.execute(
                sql + " ORDER BY m.created_at DESC,m.rowid DESC LIMIT ?", (*params, limit))]
        pattern = re.compile("|".join(map(re.escape, terms)), re.I)
        for row in rows:
            text = row["content"]
            match = pattern.search(text)
            start = max(0, match.start() - 100) if match else 0
            row["content"] = ("…" if start else "") + text[start:start + 498] + ("…" if len(text) > start + 498 else "")
        return rows

    def message_page(self, connection: sqlite3.Connection, conversation_id: str, limit: int,
                     before: str | None = None) -> tuple[list[dict[str, Any]], bool]:
        """Read one page newest-first via the index, then return it in display order."""
        query = "SELECT * FROM messages WHERE conversation_id=?"
        parameters: tuple = (conversation_id,)
        tool_overlap = 32
        if before is not None:
            anchor = connection.execute(
                "SELECT created_at,rowid FROM messages WHERE id=? AND conversation_id=?",
                (before, conversation_id),
            ).fetchone()
            if anchor is None:
                raise KeyError(before)
            query += " AND (created_at,rowid) < (?,?)"
            parameters += tuple(anchor)
        cursor = connection.execute(query + " ORDER BY created_at DESC,rowid DESC LIMIT ?",
                                    (*parameters, limit + tool_overlap + 1))
        rows = cursor.fetchmany(limit)
        next_row = cursor.fetchone()
        # Keep a contiguous tool call and its results together at the older edge.
        if rows and rows[-1]["role"] == "tool":
            for _ in range(tool_overlap):
                if next_row is None or next_row["role"] not in ("tool", "assistant_tool_call"):
                    break
                rows.append(next_row)
                next_row = cursor.fetchone()
                if rows[-1]["role"] == "assistant_tool_call":
                    break
        return [dict(row) for row in reversed(rows)], next_row is not None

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
        result = self._transaction(update)
        if result is not None:
            self._notify_run(id)
        return result

    def runs(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._connection() as c:
            return [dict(r) for r in c.execute("SELECT * FROM runs WHERE conversation_id = ? ORDER BY created_at, rowid", (conversation_id,))]

    def latest_run(self, conversation_id: str, *, connection=None) -> dict[str, Any] | None:
        with (nullcontext(connection) if connection is not None else self._connection()) as c:
            return self._dict(c.execute("SELECT * FROM runs WHERE conversation_id=? "
                                        "ORDER BY created_at DESC,rowid DESC LIMIT 1", (conversation_id,)).fetchone())

    def conversation_used_tools(self, conversation_id: str, tools: Any) -> bool:
        """True when any run of the conversation started one of ``tools``."""
        names = sorted(tools)
        if not names:
            return False
        marks = ",".join("?" for _ in names)
        with self._connection() as c:
            row = c.execute(
                "SELECT 1 FROM events e JOIN runs r ON r.id=e.run_id WHERE r.conversation_id=? "
                f"AND e.kind='tool_started' AND json_extract(e.data,'$.tool') IN ({marks}) LIMIT 1",
                (conversation_id, *names)).fetchone()
        return row is not None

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
            return run_ids

        interrupted = self._transaction(interrupt)
        for run_id in interrupted:
            self._notify_run(run_id)
        return len(interrupted)

    def add_event(self, run_id: str, kind: str, data: Any) -> dict[str, Any] | None:
        now, encoded = _now(), json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        def insert(c):
            if not c.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone():
                return None
            cur = c.execute("INSERT INTO events(run_id, kind, data, created_at) VALUES (?, ?, ?, ?)", (run_id, kind, encoded, now))
            return {"id": cur.lastrowid, "run_id": run_id, "kind": kind, "data": json.loads(encoded), "created_at": now}
        result = self._transaction(insert)
        if result is not None:
            self._notify_run(run_id)
        return result

    def events(self, run_id: str, after: int = 0, *, kind: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM events WHERE run_id=? AND id>?"
        parameters: tuple = (run_id, after)
        if kind is not None:
            query += " AND kind=?"
            parameters += (kind,)
        with self._connection() as c:
            rows = c.execute(query + " ORDER BY id", parameters)
            return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    @contextmanager
    def run_event_notifications(self, run_id: str):
        """Wake a stream after a committed event or run status update."""
        wake = asyncio.Event()
        waiter = (asyncio.get_running_loop(), wake)
        with self._run_waiters_lock:
            self._run_waiters.setdefault(run_id, set()).add(waiter)
        try:
            yield wake
        finally:
            with self._run_waiters_lock:
                waiters = self._run_waiters[run_id]
                waiters.remove(waiter)
                if not waiters:
                    del self._run_waiters[run_id]

    def _notify_run(self, run_id: str) -> None:
        with self._run_waiters_lock:
            waiters = tuple(self._run_waiters.get(run_id, ()))
        for loop, wake in waiters:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                # A subscriber can disconnect and close its loop during a write.
                pass

    def add_memory(self, content: str, scope: str = "project", source: str = "user",
                   repository_id: str | None = None, *, kind: str = "note", key: str | None = None,
                   checked_at: str | None = None, expires_at: str | None = None,
                   repo_revision: str | None = None, supersedes_id: str | None = None,
                   embedding: list[float] | None = None, run_id: str | None = None,
                   run_statuses: tuple[str, ...] = ("running",)) -> dict[str, Any]:
        """Save a memory. With ``run_id`` the write happens only while that run is still in one of
        ``run_statuses``. Automatic writes also require the run to still be latest in its conversation.
        The check and insert share one transaction, so a cancelled or overtaken extraction saves nothing."""
        now, ident = _now(), str(uuid.uuid4())
        if not isinstance(kind, str) or kind not in {"note", "preference", "decision", "fact"}:
            raise ValueError("Invalid memory kind")
        if not isinstance(scope, str) or scope not in {"user", "project"}:
            raise ValueError("Invalid memory scope")
        if key is not None and (not isinstance(key, str) or len(key.strip()) > 300):
            raise ValueError("Memory key must be text up to 300 characters")
        if kind != "note" and (not isinstance(key, str) or not key.strip()):
            raise ValueError("Structured memories require a key")
        if scope == "user" and repository_id is not None:
            raise ValueError("User memories cannot have a repository")
        if kind == "fact" and (not checked_at or not expires_at):
            raise ValueError("Facts require checked_at and expires_at")
        if kind == "fact" and scope == "project" and repository_id and not repo_revision:
            raise ValueError("Repository facts require repo_revision")
        if kind != "fact" and any(value is not None for value in (checked_at, expires_at, repo_revision)):
            raise ValueError("Fact metadata is only valid for facts")
        if repo_revision is not None and (kind != "fact" or scope != "project" or repository_id is None):
            raise ValueError("repo_revision requires a repository fact")
        item = {"id": ident, "content": content, "scope": scope, "source": source,
                "created_at": now, "updated_at": now, "kind": kind,
                "memory_key": key.strip() if key else None, "checked_at": checked_at,
                "expires_at": expires_at, "repo_revision": repo_revision,
                "supersedes_id": supersedes_id, "superseded_by": None,
                "repository_id": repository_id}

        if embedding is None:  # Callers that embedded a batch already pass the unit vector.
            vector = self._embed_texts([content])
            embedding = vector[0] if vector else None
        blob = pack(embedding) if embedding else None
        model = self._embedding_fingerprint(len(embedding)) if blob else None

        def add(conn):
            if run_id is not None:
                run = conn.execute("SELECT status,conversation_id FROM runs WHERE id=?", (run_id,)).fetchone()
                if run is None or run["status"] not in run_statuses:
                    raise MemoryRunInactive("The run is no longer active; the memory was not saved")
                if source == "auto":
                    latest = self.latest_run(run["conversation_id"], connection=conn)
                    if latest is None or latest["id"] != run_id:
                        raise MemoryRunInactive("A newer run already started; the memory was not saved")
            previous = None
            if supersedes_id:
                previous = conn.execute("SELECT m.*,p.repository_id FROM memories m LEFT JOIN memory_projects p "
                                        "ON p.memory_id=m.id WHERE m.id=?", (supersedes_id,)).fetchone()
                if previous is None:
                    raise ValueError("Memory to replace was not found")
                if previous["superseded_by"]:
                    raise ValueError("Memory has already been replaced")
                if conn.execute("SELECT 1 FROM verification_provenance WHERE memory_id=?", (supersedes_id,)).fetchone():
                    raise ValueError("Repository verification facts are managed from verification receipts")
                if (previous["scope"], previous["repository_id"]) != (scope, repository_id):
                    raise ValueError("Replacement must have the same scope and repository")
            conn.execute("INSERT INTO memories (id,content,scope,source,created_at,updated_at,kind,memory_key,memory_key_norm,"
                         "checked_at,expires_at,repo_revision,supersedes_id,superseded_by,embedding,embedding_model) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
                         (ident, content, scope, source, now, now, kind, item["memory_key"],
                          item["memory_key"].strip().casefold() if item["memory_key"] else None, checked_at,
                          expires_at, repo_revision, supersedes_id, blob, model))
            if repository_id:
                conn.execute("INSERT INTO memory_projects VALUES (?,?)", (ident, repository_id))
            if previous:
                conn.execute("UPDATE memories SET superseded_by=? WHERE id=?", (ident, supersedes_id))
        self._transaction(add)
        item["key"] = item.pop("memory_key")
        return item

    def record_verification_fact(self, *, content, repository_id, key, command_id, revision,
                                 checked_at, expires_at, receipt_step_id, passed):
        now, ident = _now(), str(uuid.uuid4())
        outcome = "passed" if passed else "failed"
        def write(conn):
            latest = conn.execute("SELECT observed_at FROM verification_observations "
                                  "WHERE repository_id=? AND command_id=? AND revision=?",
                                  (repository_id, command_id, revision)).fetchone()
            if latest and latest["observed_at"] >= checked_at:
                return {"stale": True}
            previous = conn.execute("SELECT v.memory_id FROM verification_provenance v "
                "JOIN memory_projects p ON p.memory_id=v.memory_id JOIN memories m ON m.id=v.memory_id "
                "WHERE p.repository_id=? AND v.command_id=? AND m.superseded_by IS NULL "
                "ORDER BY m.created_at DESC LIMIT 1", (repository_id, command_id)).fetchone()
            if previous:
                current = conn.execute("SELECT checked_at FROM memories WHERE id=?", (previous["memory_id"],)).fetchone()
                if current and current["checked_at"] and current["checked_at"] >= checked_at:
                    return {"stale": True}
            conn.execute("INSERT INTO verification_observations VALUES (?,?,?,?) "
                         "ON CONFLICT(repository_id,command_id,revision) DO UPDATE "
                         "SET observed_at=excluded.observed_at",
                         (repository_id, command_id, revision, checked_at))
            conn.execute("INSERT INTO memories (id,content,scope,source,created_at,updated_at,kind,memory_key,"
                "memory_key_norm,checked_at,expires_at,repo_revision,supersedes_id) "
                "VALUES (?,?, 'project','repository_verification',?,?,'fact',?,?,?,?,?,?)",
                (ident, content, now, now, key, key.strip().casefold(), checked_at, expires_at, revision,
                 previous["memory_id"] if previous else None))
            conn.execute("INSERT INTO memory_projects VALUES (?,?)", (ident, repository_id))
            conn.execute("INSERT INTO verification_provenance VALUES (?,?,?,?)",
                         (ident, command_id, receipt_step_id, outcome))
            if previous:
                conn.execute("UPDATE memories SET superseded_by=? WHERE id=?", (ident, previous["memory_id"]))
            return previous["memory_id"] if previous else None
        supersedes_id = self._transaction(write)
        if isinstance(supersedes_id, dict) and supersedes_id.get("stale"):
            return None
        if supersedes_id is None:
            existing = self.verification_fact(repository_id, command_id, revision)
            if existing and existing.get("provenance", {}).get("receipt_step_id") != receipt_step_id:
                return existing
        return {"id": ident, "content": content, "scope": "project", "source": "repository_verification",
            "created_at": now, "updated_at": now, "kind": "fact", "key": key,
            "checked_at": checked_at, "expires_at": expires_at, "repo_revision": revision,
            "supersedes_id": supersedes_id, "superseded_by": None, "repository_id": repository_id,
            "provenance": {"kind": "repository_verification", "command_id": command_id,
                "revision": revision, "receipt_step_id": receipt_step_id, "outcome": outcome}}

    def verification_fact(self, repository_id, command_id, revision):
        with self._connection() as conn:
            row = conn.execute("SELECT m.*,p.repository_id,v.command_id,v.receipt_step_id,v.outcome "
                "FROM verification_provenance v JOIN memories m ON m.id=v.memory_id "
                "JOIN memory_projects p ON p.memory_id=m.id WHERE p.repository_id=? AND v.command_id=? "
                "AND m.repo_revision=? AND m.superseded_by IS NULL ORDER BY m.created_at DESC LIMIT 1",
                (repository_id, command_id, revision)).fetchone()
        if not row:
            return None
        item = self._memory_dict(row)
        item["provenance"] = {"kind": "repository_verification", "command_id": row["command_id"],
            "revision": row["repo_revision"], "receipt_step_id": row["receipt_step_id"], "outcome": row["outcome"]}
        return item

    def invalidate_verification_facts(self, repository_id, command_id, revision, checked_at):
        now = _now()
        def invalidate(conn):
            conn.execute("INSERT INTO verification_observations VALUES (?,?,?,?) "
                         "ON CONFLICT(repository_id,command_id,revision) DO UPDATE "
                         "SET observed_at=excluded.observed_at "
                         "WHERE excluded.observed_at>verification_observations.observed_at",
                         (repository_id, command_id, revision, checked_at))
            conn.execute(
                "UPDATE memories SET expires_at=?,updated_at=? WHERE repo_revision=? AND checked_at<=? AND id IN (SELECT v.memory_id "
                "FROM verification_provenance v JOIN memory_projects p ON p.memory_id=v.memory_id "
                "WHERE p.repository_id=? AND v.command_id=?) AND expires_at>?",
                (now, now, revision, checked_at, repository_id, command_id, now))
        self._transaction(invalidate)

    @staticmethod
    def _memory_dict(row) -> dict[str, Any]:
        item = dict(row)
        item["key"] = item.pop("memory_key", None)
        item.pop("memory_key_norm", None)
        item.pop("embedding", None)
        item.pop("embedding_model", None)
        if item.get("command_id"):
            item["provenance"] = {"kind": "repository_verification", "command_id": item.pop("command_id"),
                "revision": item.get("repo_revision"), "receipt_step_id": item.pop("receipt_step_id"),
                "outcome": item.pop("outcome")}
        return item

    def list_memories(self) -> list[dict[str, Any]]:
        with self._connection() as c:
            rows = c.execute("SELECT m.*,p.repository_id,v.command_id,v.receipt_step_id,v.outcome FROM memories m "
                "LEFT JOIN memory_projects p ON p.memory_id=m.id LEFT JOIN verification_provenance v ON v.memory_id=m.id "
                "ORDER BY m.created_at,m.id")
            items = [self._memory_dict(r) for r in rows]
            for item in items:
                if item.get("command_id"):
                    item["provenance"] = {"kind": "repository_verification", "command_id": item.pop("command_id"),
                        "revision": item.get("repo_revision"), "receipt_step_id": item.pop("receipt_step_id"),
                        "outcome": item.pop("outcome")}
            return items

    def _embed_texts(self, texts: list[str]) -> list[list[float]] | None:
        """Unit-length embeddings, or None whenever embedding is unavailable. Never raises."""
        if self.embedder is None or not texts:
            return None
        try:
            vectors = self.embedder.embed(list(texts))
            if not vectors or len(vectors) != len(texts):
                return None
            normalized = [normalize([float(x) for x in vector]) for vector in vectors]
            return None if any(vector is None for vector in normalized) else normalized
        except Exception:
            return None

    def _embedding_base(self) -> str:
        """Endpoint host and model name; two servers or models never share vectors."""
        model = str(getattr(self.embedder, "model", None) or "default")
        endpoint = str(getattr(self.embedder, "endpoint", None) or "")
        try:
            parts = urlsplit(endpoint)
            host = f"{parts.hostname or ''}:{parts.port or ''}" if endpoint else ""
        except ValueError:
            host = ""
        return f"{host}|{model}" if host else model

    def _embedding_fingerprint(self, dimension: int) -> str:
        return f"{self._embedding_base()}|{int(dimension)}"

    def backfill_embeddings(self, limit: int = 64, repository_id: str | None = None, *,
                            every_scope: bool = False) -> int:
        """Embed visible memories that lack a vector or whose vector came from another endpoint, model
        or dimension. Only memories in the given scope are selected, so another repository's text is
        never sent to the embedding server. Each vector is committed on its own and a bad one is skipped.
        Returns the number filled; 0 when unavailable."""
        if self.embedder is None:
            return 0
        base = self._embedding_base()
        known = self._embedding_fingerprint(self._embed_dim) if self._embed_dim else None
        scope, scope_params = self._scope_clause(repository_id, every_scope)
        with self._connection() as c:
            rows = c.execute(
                "SELECT m.id,m.content FROM memories m LEFT JOIN memory_projects p ON p.memory_id=m.id "
                "WHERE (m.embedding IS NULL OR m.embedding_model IS NULL OR "
                "substr(m.embedding_model,1,?)!=? OR (? IS NOT NULL AND m.embedding_model!=?)) AND " + scope
                + " ORDER BY m.created_at DESC LIMIT ?",
                (len(base) + 1, base + "|", known, known, *scope_params, limit + len(self._backfill_failed))).fetchall()
        rows = [row for row in rows if (row["id"], row["content"]) not in self._backfill_failed][:limit]
        if not rows or self.embedder is None:
            return 0
        try:
            vectors = self.embedder.embed([row["content"] for row in rows])
        except Exception:
            return 0
        if not vectors or len(vectors) != len(rows):
            return 0
        filled = 0
        for row, raw in zip(rows, vectors):
            try:
                vector = normalize([float(x) for x in raw])
            except (TypeError, ValueError):
                vector = None
            if vector is not None:
                self._embed_dim = len(vector)
            if vector is None:
                self._backfill_failed.add((row["id"], row["content"]))
                continue
            try:
                done = self._transaction(lambda c, row=row, vector=vector: c.execute(
                    "UPDATE memories SET embedding=?,embedding_model=? WHERE id=? AND content=?",
                    (pack(vector), self._embedding_fingerprint(len(vector)), row["id"], row["content"])).rowcount)
            except sqlite3.Error:
                continue
            filled += 1 if done else 0
        return filled

    @staticmethod
    def _scope_clause(repository_id: str | None, every_scope: bool = False) -> tuple[str, tuple]:
        """Memories visible to one repository: user memories plus its own project memories. With no
        repository, only unbound project memories, never another repository's."""
        # Management views (every_scope) also keep replaced history and, with no repository, search all of them.
        current = "" if every_scope else "m.superseded_by IS NULL AND "
        if repository_id:
            return current + "(m.scope='user' OR p.repository_id=?)", (repository_id,)
        if every_scope:
            return "1=1", ()
        return current + "(m.scope='user' OR (m.scope='project' AND p.repository_id IS NULL))", ()

    def semantic_memories(self, query: str, limit: int = 20, repository_id: str | None = None,
                          min_score: float = 0.3, *, vector: list[float] | None = None,
                          backfill: bool = True, every_scope: bool = False) -> list[tuple[dict[str, Any], float]]:
        """Memories ranked by cosine similarity to the query, best first. Only vectors from the current
        embedding model are compared."""
        if vector is None:
            vectors = self._embed_texts([query])
            if not vectors:
                return []
            vector = vectors[0]
        if backfill:
            self.backfill_embeddings(repository_id=repository_id, every_scope=every_scope)
        scope, params = self._scope_clause(repository_id, every_scope)
        with self._connection() as c:
            rows = c.execute("SELECT m.*,p.repository_id,v.command_id,v.receipt_step_id,v.outcome FROM memories m "
                             "LEFT JOIN memory_projects p ON p.memory_id=m.id "
                             "LEFT JOIN verification_provenance v ON v.memory_id=m.id "
                             "WHERE m.embedding IS NOT NULL AND m.embedding_model=? AND "
                             + scope, (self._embedding_fingerprint(len(vector)), *params)).fetchall()
        scored = []
        for row in rows:
            other = unpack(row["embedding"])
            score = cosine(vector, other) if other else 0.0
            if score >= min_score:
                scored.append((self._memory_dict(row), score))
        scored.sort(key=lambda pair: (-pair[1], pair[0]["id"]))
        return scored[:limit]

    def search_memories(self, query: str, limit: int = 5, repository_id: str | None = None, *,
                        every_scope: bool = False, use_embeddings: bool = True) -> list[dict[str, Any]]:
        """Keyword search, fused with embedding similarity (reciprocal rank) when an embedder works."""
        limit = max(0, min(int(limit), 100))
        if not query.strip() or limit == 0:
            return []
        if not use_embeddings or self.embedder is None:
            return self._keyword_memories(query, limit, repository_id, every_scope)
        pool = max(limit * 3, 20)
        keyword = self._keyword_memories(query, pool, repository_id, every_scope)
        semantic = [item for item, _ in self.semantic_memories(
            query, pool, repository_id, every_scope=every_scope)]  # Backfills once.
        if not semantic:
            return keyword[:limit]
        scores: dict[str, float] = {}
        by_id: dict[str, dict[str, Any]] = {}
        for ranking in (keyword, semantic):
            for rank, item in enumerate(ranking):
                scores[item["id"]] = scores.get(item["id"], 0.0) + 1.0 / (60 + rank)
                by_id.setdefault(item["id"], item)
        order = sorted(scores, key=lambda ident: (-scores[ident], ident))
        return [by_id[ident] for ident in order[:limit]]

    def _keyword_memories(self, query: str, limit: int, repository_id: str | None = None,
                          every_scope: bool = False) -> list[dict[str, Any]]:
        terms = dict.fromkeys(term.lower() for term in re.findall(r"[\w]+", query) if len(term) > 1)
        meaningful = [term for term in terms if term not in MEMORY_STOP_WORDS][:24]
        if not meaningful:
            return []
        join = (" LEFT JOIN memory_projects p ON p.memory_id=m.id "
                "LEFT JOIN verification_provenance v ON v.memory_id=m.id ")
        scope, scope_params = self._scope_clause(repository_id, every_scope)
        with self._connection() as c:
            if self._fts:
                expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in meaningful)
                try:
                    rows = c.execute("SELECT m.*,p.repository_id,v.command_id,v.receipt_step_id,v.outcome FROM memories_fts f JOIN memories m ON m.rowid=f.rowid"
                                     + join + "WHERE memories_fts MATCH ?"
                                     + " AND " + scope
                                     + " ORDER BY bm25(memories_fts),m.created_at DESC LIMIT ?",
                                     (expression, *scope_params, limit))
                    return [self._memory_dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass
            matches = " OR ".join("m.content LIKE ? ESCAPE '\\'" for _ in meaningful)
            needles = ["%" + term.replace("_", "\\_") + "%" for term in meaningful]
            return [self._memory_dict(r) for r in c.execute("SELECT m.*,p.repository_id,v.command_id,v.receipt_step_id,v.outcome FROM memories m" + join
                        + "WHERE " + scope + " AND "
                        + "(" + matches + ") ORDER BY m.created_at DESC LIMIT ?",
                        ((*scope_params, *needles, limit)))]

    def prompt_memories(self, query: str, *, repository_id: str | None = None,
                        repo_revision: str | None = None, limit: int = 4) -> dict[str, list[dict[str, Any]]]:
        """Return fresh, applicable typed memories and value-free conflict keys."""
        limit = max(0, min(int(limit), 100))
        if limit == 0:
            return {"memories": [], "conflicts": []}
        terms = list(dict.fromkeys(term.casefold() for term in re.findall(r"[\w]+", query)
                                   if len(term) > 1 and term.casefold() not in MEMORY_STOP_WORDS))[:24]
        if not terms:
            return {"memories": [], "conflicts": []}
        if repository_id:
            scope_clause = " AND (m.scope='user' OR (m.scope='project' AND p.repository_id=?))"
            scope_args = (repository_id,)
        else:
            scope_clause = " AND (m.scope='user' OR (m.scope='project' AND p.repository_id IS NULL))"
            scope_args = ()
        with self._connection() as conn:
            if self._fts:
                expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
                fts_failed = False
                try:
                    relevant = [dict(row) for row in conn.execute(
                        "SELECT m.*,p.repository_id FROM memories_fts f JOIN memories m ON m.rowid=f.rowid "
                        "LEFT JOIN memory_projects p ON p.memory_id=m.id WHERE memories_fts MATCH ? "
                        "AND m.kind IN ('preference','decision','fact') AND m.source!='repository_verification' AND m.superseded_by IS NULL "
                        "AND (m.kind!='fact' OR julianday(m.expires_at) > julianday('now')) "
                        + scope_clause + " ORDER BY bm25(memories_fts),m.created_at DESC LIMIT 500",
                        (expression, *scope_args))]
                    if terms:
                        key_hits = conn.execute(
                            "SELECT m.*,p.repository_id FROM memories m LEFT JOIN memory_projects p ON p.memory_id=m.id "
                            "WHERE m.kind IN ('preference','decision','fact') AND m.source!='repository_verification' AND m.superseded_by IS NULL "
                        "AND (m.kind!='fact' OR julianday(m.expires_at) > julianday('now')) "
                            "AND (" + " OR ".join("m.memory_key_norm LIKE ?" for _ in terms) + ") "
                            + scope_clause + " ORDER BY m.created_at DESC,m.id LIMIT 500",
                            (*tuple(f"%{term}%" for term in terms), *scope_args))
                        relevant.extend(dict(row) for row in key_hits)
                except sqlite3.OperationalError:
                    fts_failed = True
            else:
                fts_failed = True
            if fts_failed:
                token_conditions = " OR ".join("m.content LIKE ? OR m.memory_key LIKE ?" for _ in terms)
                like_params = tuple(value for term in terms for value in (f"%{term}%", f"%{term}%"))
                relevant = [dict(row) for row in conn.execute(
                    "SELECT m.*,p.repository_id FROM memories m LEFT JOIN memory_projects p ON p.memory_id=m.id "
                    "WHERE m.kind IN ('preference','decision','fact') AND m.source!='repository_verification' AND m.superseded_by IS NULL "
                        "AND (m.kind!='fact' OR julianday(m.expires_at) > julianday('now')) AND (" +
                    token_conditions + ")" + scope_clause + " ORDER BY m.created_at DESC,m.id LIMIT 500",
                    (*like_params, *scope_args))]
            # Expand each bounded search hit to every active sibling key before
            # applying freshness, scope, relevance, or output-limit checks.
            keys = list(dict.fromkeys(row["memory_key"].strip().casefold() for row in relevant
                                      if row.get("memory_key") and row["memory_key"].strip()))
            if keys:
                placeholders = ",".join("?" for _ in keys)
                siblings = [dict(row) for row in conn.execute(
                    "SELECT m.*,p.repository_id FROM memories m LEFT JOIN memory_projects p ON p.memory_id=m.id "
                    "WHERE m.kind IN ('preference','decision','fact') AND m.source!='repository_verification' AND m.superseded_by IS NULL "
                        "AND (m.kind!='fact' OR julianday(m.expires_at) > julianday('now')) "
                    f"AND m.memory_key_norm IN ({placeholders})" + scope_clause,
                    (*keys, *scope_args))]
                # The same row can be selected both as a hit and as a sibling.
                rows_by_id = {row["id"]: row for row in relevant}
                rows_by_id.update({row["id"]: row for row in siblings})
                rows = list(rows_by_id.values())
            else:
                rows = []

        now = datetime.now(timezone.utc)
        candidates = []
        for row in rows:
            if row["kind"] not in {"preference", "decision", "fact"} or not row.get("memory_key"):
                continue
            if row["scope"] == "user":
                if row.get("repository_id"):
                    continue
            elif repository_id:
                # Generic project memories and memories from every other repo
                # are ambiguous once the active repository is known.
                if row.get("repository_id") != repository_id:
                    continue
            elif row.get("repository_id"):
                continue
            if row["kind"] == "fact":
                if not row.get("checked_at") or not row.get("expires_at"):
                    continue
                try:
                    checked = datetime.fromisoformat(row["checked_at"].replace("Z", "+00:00"))
                    expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
                    if checked.tzinfo is None or expires.tzinfo is None or checked > now or expires <= now:
                        continue
                except (TypeError, ValueError):
                    continue
                if row.get("repository_id") and (not row.get("repo_revision")
                                                  or not repo_revision
                                                  or row["repo_revision"] != repo_revision):
                    continue
            row["key"] = row.pop("memory_key")
            row.pop("memory_key_norm", None)
            row.pop("embedding", None)
            row.pop("embedding_model", None)
            row["status"] = "current"
            candidates.append(row)

        # Group before search filtering so an unranked sibling value cannot
        # leak into the prompt merely because it fell beyond a result cutoff.
        ranked: dict[str, list[dict[str, Any]]] = {}
        for row in candidates:
            ranked.setdefault(row["key"].strip().casefold(), []).append(row)
        selected, conflicts = [], []
        for normalized_key, group in ranked.items():
            project_rows = [row for row in group if row["scope"] == "project"]
            chosen = project_rows or [row for row in group if row["scope"] == "user"]
            haystack = set(re.findall(r"[\w]+", " ".join(
                f"{row['key']} {row['content']}" for row in group).casefold()))
            if not any(term in haystack for term in terms):
                continue
            values: dict[str, dict[str, Any]] = {}
            for row in chosen:
                values.setdefault(row["content"].strip(), row)
            if len(values) > 1:
                conflicts.append(normalized_key)
                continue
            # Equivalent values collapse to the most recent single record.
            selected.append(max(values.values(), key=lambda row: (row["created_at"], row["id"])))

        # Prefer exact term coverage, then recency; deterministic IDs break ties.
        def relevance(row):
            value = set(re.findall(r"[\w]+", f"{row['key']} {row['content']}".casefold()))
            created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp()
            return (-sum(term in value for term in terms), -created, row["id"])
        selected.sort(key=relevance)
        conflicts.sort()
        return {"memories": selected[:limit], "conflicts": conflicts}

    def update_memory(self, id: str, content: str) -> dict[str, Any] | None:
        now = _now()
        def update(c):
            previous = c.execute("SELECT m.*,p.repository_id FROM memories m LEFT JOIN memory_projects p "
                                 "ON p.memory_id=m.id WHERE m.id=?", (id,)).fetchone()
            if previous is None:
                return None
            if previous["superseded_by"]:
                raise ValueError("Memory has already been replaced")
            if c.execute("SELECT 1 FROM verification_provenance WHERE memory_id=?", (id,)).fetchone():
                raise ValueError("Repository verification facts are managed from verification receipts")
            if previous["kind"] == "note":
                c.execute("UPDATE memories SET content=?,updated_at=?,embedding=NULL,embedding_model=NULL WHERE id=?", (content, now, id))
                row = c.execute("SELECT m.*,p.repository_id FROM memories m LEFT JOIN memory_projects p "
                                "ON p.memory_id=m.id WHERE m.id=?", (id,)).fetchone()
                return self._memory_dict(row)
            ident = str(uuid.uuid4())
            checked_at = None if previous["kind"] == "fact" else previous["checked_at"]
            c.execute("INSERT INTO memories (id,content,scope,source,created_at,updated_at,kind,memory_key,memory_key_norm,"
                      "checked_at,expires_at,repo_revision,supersedes_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (ident, content, previous["scope"], previous["source"], now, now, previous["kind"],
                       previous["memory_key"], previous["memory_key_norm"], checked_at, previous["expires_at"],
                       previous["repo_revision"], id))
            if previous["repository_id"]:
                c.execute("INSERT INTO memory_projects VALUES (?,?)", (ident, previous["repository_id"]))
            c.execute("UPDATE memories SET superseded_by=? WHERE id=?", (ident, id))
            row = c.execute("SELECT m.*,p.repository_id FROM memories m LEFT JOIN memory_projects p "
                            "ON p.memory_id=m.id WHERE m.id=?", (ident,)).fetchone()
            return self._memory_dict(row)
        return self._transaction(update)

    def profile_memories(self, limit: int = 20, exclude_keys: Any = ()) -> list[dict[str, Any]]:
        """Current user-scope preferences and notes, most recently updated first. Memories whose key is
        in ``exclude_keys`` (a run's ignored memories) are left out before the limit applies."""
        excluded = sorted({key.strip().casefold() for key in exclude_keys or () if isinstance(key, str) and key.strip()})
        skip = ("AND (m.memory_key_norm IS NULL OR m.memory_key_norm NOT IN (" + ",".join("?" for _ in excluded) + ")) "
                if excluded else "")
        with self._connection() as c:
            rows = c.execute("SELECT m.* FROM memories m LEFT JOIN memory_projects p ON p.memory_id=m.id "
                             "WHERE m.scope='user' AND p.repository_id IS NULL AND m.kind IN ('preference','note') "
                             "AND m.superseded_by IS NULL AND m.source!='repository_verification' " + skip
                             + "ORDER BY m.updated_at DESC,m.id LIMIT ?", (*excluded, max(0, min(int(limit), 100))))
            return [self._memory_dict(r) for r in rows]

    def delete_memory(self, id: str) -> bool:
        def delete(conn):
            memory = conn.execute("SELECT supersedes_id,superseded_by FROM memories WHERE id=?", (id,)).fetchone()
            if memory is None:
                return False
            previous, replacement = memory["supersedes_id"], memory["superseded_by"]
            if replacement:
                conn.execute("UPDATE memories SET supersedes_id=? WHERE id=? AND supersedes_id=?",
                             (previous, replacement, id))
            if previous:
                conn.execute("UPDATE memories SET superseded_by=? WHERE id=? AND superseded_by=?",
                             (replacement, previous, id))
            return bool(conn.execute("DELETE FROM memories WHERE id=?", (id,)).rowcount)
        return self._transaction(delete)

    def record_memory_sighting(self, memory_id: str, conversation_id: str, run_id: str | None = None) -> int:
        """Record the latest sighting per conversation and count distinct conversations in the last 90 days."""

        def record(conn):
            now = _now()
            if run_id is not None:
                latest = self.latest_run(conversation_id, connection=conn)
                if latest is None or latest["id"] != run_id or latest["status"] not in {"running", "completed"}:
                    return 0
            if conn.execute("SELECT 1 FROM memories WHERE id=? AND superseded_by IS NULL", (memory_id,)).fetchone() is None:
                return 0
            conn.execute("INSERT INTO memory_sightings VALUES (?,?,?,?) "
                         "ON CONFLICT(memory_id, conversation_id) DO UPDATE SET "
                         "seen_at=excluded.seen_at,run_id=excluded.run_id WHERE excluded.seen_at > memory_sightings.seen_at",
                         (memory_id, conversation_id, run_id, now))
            return conn.execute("SELECT COUNT(*) FROM memory_sightings WHERE memory_id=? AND seen_at>=?",
                                (memory_id, _memory_cutoff(now))).fetchone()[0]
        return self._transaction(record)

    def prune_memory_history(self) -> None:
        """Remove old dismissed suggestions and sightings, preserving the one-suggestion-per-memory rule."""
        cutoff = _memory_cutoff(_now())

        def prune(conn):
            conn.execute("INSERT OR IGNORE INTO pruned_memory_suggestions(memory_id) "
                         "SELECT m.id FROM suggestions s JOIN memories m ON m.id=s.memory_id "
                         "WHERE s.status='dismissed' AND s.decided_at<? AND s.kind='memory_md'", (cutoff,))
            conn.execute("DELETE FROM suggestions WHERE status='dismissed' AND decided_at<?", (cutoff,))
            conn.execute("DELETE FROM memory_sightings WHERE seen_at<?", (cutoff,))
        self._transaction(prune)

    def add_suggestion(self, kind: str, text: str, *, memory_id: str | None = None,
                       run_id: str | None = None) -> dict[str, Any] | None:
        """Save a pending suggestion for the owner. A memory is suggested for MEMORY.md at most once,
        whatever the owner decided; returns None when it already was."""
        if kind not in {"memory_md", "improvement"}:
            raise ValueError("Invalid suggestion kind")
        if not isinstance(text, str) or not text.strip() or len(text) > 1_000:
            raise ValueError("Suggestion text must be 1 to 1000 characters")
        item = {"id": str(uuid.uuid4()), "kind": kind, "text": text.strip(), "memory_id": memory_id,
                "run_id": run_id, "status": "pending", "created_at": _now(), "decided_at": None}

        def add(conn):
            if kind == "memory_md" and memory_id is not None and conn.execute(
                    "SELECT 1 FROM pruned_memory_suggestions WHERE memory_id=?", (memory_id,)).fetchone():
                return None
            try:
                conn.execute("INSERT INTO suggestions VALUES (:id,:kind,:text,:memory_id,:run_id,:status,"
                             ":created_at,:decided_at)", item)
            except sqlite3.IntegrityError:
                return None
            return item
        return self._transaction(add)

    def suggestions(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self._connection() as c:
            if status:
                rows = c.execute("SELECT * FROM suggestions WHERE status=? ORDER BY created_at DESC,id LIMIT ?",
                                 (status, limit))
            else:
                rows = c.execute("SELECT * FROM suggestions ORDER BY created_at DESC,id LIMIT ?", (limit,))
            return [dict(row) for row in rows]

    def suggestion(self, suggestion_id: str) -> dict[str, Any] | None:
        with self._connection() as c:
            return self._dict(c.execute("SELECT * FROM suggestions WHERE id=?", (suggestion_id,)).fetchone())

    def decide_suggestion(self, suggestion_id: str, status: str, *,
                          append_memory: Callable[[str], None] | None = None) -> dict[str, Any] | None:
        """Decide a pending suggestion once. A memory append holds the writer lock so corrections cannot
        supersede the source between validation and promotion. The callback must not write to this store."""
        if status not in {"accepted", "dismissed"}:
            raise ValueError("Invalid suggestion decision")
        now = _now()

        def decide(conn):
            item = self._dict(conn.execute("SELECT * FROM suggestions WHERE id=? AND status='pending'",
                                           (suggestion_id,)).fetchone())
            if item is None:
                return None
            promote = status == "accepted" and item["kind"] == "memory_md"
            text = item["text"]
            if promote and (append_memory is None or not conn.execute(
                    "SELECT 1 FROM memories WHERE id=? AND content=? AND source='auto' "
                    "AND scope='user' AND superseded_by IS NULL", (item["memory_id"], text)).fetchone()):
                raise MemoryPromotionUnavailable
            conn.execute("UPDATE suggestions SET status=?,decided_at=? WHERE id=?", (status, now, suggestion_id))
            if promote and append_memory is not None:
                append_memory(text)
            return {**item, "status": status, "decided_at": now}
        return self._transaction(decide)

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
                     evidence_episode_id: str | None = None, provenance: str | None = None) -> dict[str, Any] | None:
        now, ident = _now(), str(uuid.uuid4())

        def create(conn):
            existing = conn.execute("SELECT * FROM skills WHERE evidence_episode_id = ?", (evidence_episode_id,)).fetchone()
            if existing:
                return dict(existing)
            if evidence_episode_id and not conn.execute("SELECT 1 FROM episodes WHERE id = ?", (evidence_episode_id,)).fetchone():
                return None
            conn.execute(
                "INSERT INTO skills(id, title, description, instructions, evidence_episode_id, status, "
                "success_count, failure_count, last_used_at, created_at, updated_at, provenance) "
                "VALUES (?, ?, ?, ?, ?, 'draft', 0, 0, NULL, ?, ?, ?)",
                (ident, str(title), str(description), str(instructions), evidence_episode_id, now, now,
                 None if provenance is None else str(provenance)),
            )
            return dict(conn.execute("SELECT * FROM skills WHERE id = ?", (ident,)).fetchone())

        return self._transaction(create)

    def get_skill(self, id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            return self._dict(conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone())

    def list_skills(self, status: str | None = None) -> list[dict[str, Any]]:
        if status is not None and status not in SKILL_STATUSES:
            raise ValueError("status must be 'draft', 'active', 'paused', or 'rejected'")
        with self._connection() as conn:
            if status is None:
                rows = conn.execute("SELECT * FROM skills ORDER BY created_at DESC, id")
            else:
                rows = conn.execute("SELECT * FROM skills WHERE status = ? ORDER BY created_at DESC, id", (status,))
            return [dict(row) for row in rows]

    def update_skill(self, id: str, title: str | None = None, description: str | None = None,
                     instructions: str | None = None, status: str | None = None, *,
                     require_gate: bool = False) -> dict[str, Any] | None:
        """Update a skill. With ``require_gate`` a write that leaves the skill active is refused (ValueError)
        unless its gate record is valid for the resulting text, checked in the same transaction as the write."""
        if status is not None and status not in SKILL_STATUSES:
            raise ValueError("status must be 'draft', 'active', 'paused', or 'rejected'")
        now = _now()
        fields = {"title": title, "description": description, "instructions": instructions, "status": status}

        def update(conn):
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone()
            if not row:
                return None
            assignments, values = [], []
            for key, value in fields.items():
                if value is not None:
                    assignments.append(f"{key} = ?")
                    values.append(str(value) if key != "status" else value)
            # A text change to a skill that is not a draft invalidates whatever tested it: it goes back to
            # draft with its gate cleared (an explicit status in the same call is the caller's decision).
            if status is None and row["status"] != "draft" and any(
                    value is not None and str(value) != row[key]
                    for key, value in fields.items() if key != "status"):
                assignments.extend(("status = ?", "gate = ?"))
                values.extend(("draft", None))
            if assignments:
                assignments.append("updated_at = ?")
                values.extend((now, id))
                conn.execute(f"UPDATE skills SET {', '.join(assignments)} WHERE id = ?", values)
            result = dict(conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone())
            if require_gate and status == "active" and not skill_gate_valid(result):
                raise ValueError("This skill has not passed the eval gate for its current text.")  # rolls back
            return result

        return self._transaction(update)

    def set_skill_gate(self, id: str, status: str, gate: dict[str, Any], provenance: str | None = None, *,
                       expect_hash: str | None = None, expect_status: str | None = None) -> dict[str, Any] | None:
        """Persist an eval-gate decision (JSON) together with the status it produced.

        With ``expect_hash`` / ``expect_status`` this is a compare-and-set: if the skill's text or status
        changed since the gate started, nothing is written and ValueError is raised.
        """
        if status not in SKILL_STATUSES:
            raise ValueError("status must be 'draft', 'active', 'paused', or 'rejected'")
        now = _now()

        def update(conn):
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone()
            if not row:
                return None
            if (expect_hash is not None and skill_hash(dict(row)) != expect_hash) or (
                    expect_status is not None and row["status"] != expect_status):
                raise ValueError("The skill was edited or its status changed while the gate ran; "
                                 "nothing was recorded. Run the gate again.")
            conn.execute("UPDATE skills SET status = ?, gate = ?, updated_at = ?"
                         + (", provenance = ?" if provenance is not None else "") + " WHERE id = ?",
                         [status, json.dumps(gate), now] + ([provenance] if provenance is not None else []) + [id])
            return dict(conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone())

        return self._transaction(update)

    def force_activate_skill(self, id: str, changes: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Activate a skill that has not passed the gate, as a deliberate user override.

        The override is recorded in the skill's gate field (decision "forced", the text hash, and the
        gate record it replaced), so it can be audited and is never mistaken for a passed gate.
        """
        now = _now()

        def update(conn):
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone()
            if not row:
                return None
            merged = {**dict(row), **{key: value for key, value in (changes or {}).items()
                                       if key in ("title", "description", "instructions")}}
            previous = json.loads(row["gate"]) if row["gate"] else None
            gate = {"decision": "forced", "forced_at": now, "skill_hash": skill_hash(merged),
                    "previous_status": row["status"], "previous_gate": previous,
                    "reason": "activated by the user without a passing eval gate"}
            conn.execute("UPDATE skills SET title = ?, description = ?, instructions = ?, status = 'active', "
                         "gate = ?, updated_at = ? WHERE id = ?",
                         (merged["title"], merged["description"], merged["instructions"], json.dumps(gate), now, id))
            return dict(conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone())

        return self._transaction(update)

    def set_skill_draft(self, id: str, title: str, description: str, instructions: str, provenance: str, *,
                        expect_hash: str | None = None) -> dict[str, Any] | None:
        """Replace a still-draft skill's text (a model rewrite); other statuses are left alone.

        With ``expect_hash`` the rewrite is dropped if the user edited the draft in the meantime."""
        now = _now()

        def update(conn):
            row = conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone()
            if not row or (expect_hash is not None and skill_hash(dict(row)) != expect_hash):
                return None
            cur = conn.execute("UPDATE skills SET title = ?, description = ?, instructions = ?, provenance = ?, "
                               "updated_at = ? WHERE id = ? AND status = 'draft'",
                               (title, description, instructions, provenance, now, id))
            return dict(conn.execute("SELECT * FROM skills WHERE id = ?", (id,)).fetchone()) if cur.rowcount else None

        return self._transaction(update)

    def search_skills(self, query: str, status: str | None = "active", limit: int = 3) -> list[dict[str, Any]]:
        if status is not None and status not in SKILL_STATUSES:
            raise ValueError("status must be 'draft', 'active', 'paused', or 'rejected'")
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
