"""Durable inputs, tool receipts and acceptance criteria for a run."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import nullcontext

from .errors import RunBusyError
from .leadtools import CLAUDE, HERMES
from .coding import EDIT_TOOLS, worktree_digest
from .run_policy import RunPolicy
from .store import Store, _now

NOTHING_CHANGED = "No files have changed since the work began, so a passing check does not show that it was done"
ALREADY_PASSING = "This check already passed before the work began, so a pass does not prove the work was done"

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_inputs (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL, goal TEXT NOT NULL, config TEXT NOT NULL,
    parent_id TEXT REFERENCES runs(id), task_id TEXT
);
CREATE TABLE IF NOT EXISTS run_requests (
    request_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL UNIQUE REFERENCES runs(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_steps (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, name TEXT NOT NULL, agent TEXT, status TEXT NOT NULL,
    mutates INTEGER NOT NULL, input TEXT NOT NULL, result TEXT, started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS run_steps_run ON run_steps(run_id);
CREATE TABLE IF NOT EXISTS run_artifacts (
    step_id TEXT PRIMARY KEY REFERENCES run_steps(id) ON DELETE CASCADE, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS criteria (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    description TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    evidence TEXT, note TEXT
);
CREATE INDEX IF NOT EXISTS criteria_run ON criteria(run_id);
CREATE TABLE IF NOT EXISTS agent_profiles (
    name TEXT PRIMARY KEY, config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_agents (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    profile_name TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position >= 0),
    PRIMARY KEY(conversation_id, profile_name),
    UNIQUE(conversation_id, position)
);
CREATE TABLE IF NOT EXISTS archived_conversations (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS app_preferences (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_models (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    provider TEXT NOT NULL, model TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repositories (
    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS coding_tasks (
    id TEXT PRIMARY KEY, repository_id TEXT NOT NULL REFERENCES repositories(id),
    path TEXT NOT NULL, base TEXT NOT NULL, branch TEXT NOT NULL,
    status TEXT NOT NULL, commit_id TEXT
);
CREATE TABLE IF NOT EXISTS conversation_commitments (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', task_id TEXT, run_id TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_leases (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    owner TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS run_cancellations (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE, requested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_resumes (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    resume_at REAL NOT NULL, reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS conversation_commitments_open
ON conversation_commitments(conversation_id,status,task_id,run_id);
"""

MUTATING_TOOLS = EDIT_TOOLS | {"run_command", "run_code", "remember_memory", "start_coding_task", "start_thread", "message_thread"}
TERMINAL = {
    "completed": "run_completed", "incomplete": "run_incomplete", "failed": "run_failed",
    "cancelled": "run_cancelled", "interrupted": "run_failed",
}
DEFAULT_BUDGETS = {"tool_calls": 24, "model_turns": 30, "seconds": 360, "context_chars": 24000,
                   "verification_seconds": 60}
BUDGET_LIMITS = {"tool_calls": (1, 80), "model_turns": (2, 100), "seconds": (5, 1800),
                 "context_chars": (8000, 1_200_000), "verification_seconds": (1, 600),
                 "context_tokens": (2000, 400_000)}
LEASE_SECONDS = 30


def budgets_for(mode, overrides):
    if not isinstance(overrides, dict) or overrides.keys() - BUDGET_LIMITS.keys():
        raise ValueError("Unknown execution budget")
    budget = dict(DEFAULT_BUDGETS)
    for name, value in overrides.items():
        low, high = BUDGET_LIMITS[name]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}")
        budget[name] = value
    if "context_tokens" in overrides and "context_chars" not in overrides:
        # A token budget alone sets the size; the default character cap must not clamp it.
        budget["context_chars"] = BUDGET_LIMITS["context_chars"][1]
    return budget


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def event(conn, run_id, kind, data, now):
    conn.execute("INSERT INTO events(run_id, kind, data, created_at) VALUES (?, ?, ?, ?)",
                 (run_id, kind, encode(data), now))


class RunInactive(RuntimeError):
    """The run was finished, recovered or cancelled, so its worker must stop."""


class StopRequested(RunInactive):
    """Someone asked to stop this run, perhaps through another worker, so it may not begin anything more."""


def _may_edit(config):
    allowed = config.get("tools_allow")
    return config.get("allow_writes", True) is True and (
        allowed is None or bool(EDIT_TOOLS & set(allowed)))


class Ledger:
    def __init__(self, store: Store):
        self.store = store
        with store._connection() as conn:
            conn.executescript(SCHEMA)
            if "check_command" not in {row["name"] for row in conn.execute("PRAGMA table_info(criteria)")}:
                try:
                    conn.execute("ALTER TABLE criteria ADD COLUMN check_command TEXT")
                except sqlite3.OperationalError as exc:  # Another process added it first.
                    if "duplicate column" not in str(exc):
                        raise

    def start(self, conversation_id, provider, model, mode, goal, config, *, parent_id=None, task_id=None,
              request_id=None, request_fingerprint=None, expected_run_id=None, return_created=False, owner=None,
              planned=False, within=None):
        """Save a run that is about to work. ``planned`` starts it only while its parent's automatic resume still
        stands. ``within`` gets the connection and the new run's id, to write or refuse together with it."""
        run_id = str(uuid.uuid4())
        fingerprint = request_fingerprint or hashlib.sha256(encode({
            "conversation_id": conversation_id, "provider": provider, "model": model, "mode": mode,
            "goal": goal, "config": config, "parent_id": parent_id, "task_id": task_id,
        }).encode("utf-8")).hexdigest()
        result = {"run_id": run_id, "created": True}
        def insert(conn):
            now = _now()  # Once it is this start's turn to write, or a run that began and ended meanwhile would look newer.
            if request_id:
                existing = conn.execute(
                    "SELECT conversation_id,run_id,fingerprint FROM run_requests WHERE request_id=?",
                    (request_id,)
                ).fetchone()
                if existing:
                    if existing["conversation_id"] != conversation_id or existing["fingerprint"] != fingerprint:
                        raise ValueError("Run request ID was already used for a different request")
                    result.update(run_id=existing["run_id"], created=False)
                    return
            if expected_run_id:
                latest = conn.execute(
                    "SELECT id FROM runs WHERE conversation_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                    (conversation_id,)
                ).fetchone()
                if not latest or latest["id"] != expected_run_id:
                    raise ValueError("Continuation was not started because this conversation has a newer run")
            if parent_id:
                parent = conn.execute("SELECT r.conversation_id,i.task_id,i.goal FROM runs r "
                                      "LEFT JOIN run_inputs i ON i.run_id=r.id WHERE r.id=?", (parent_id,)).fetchone()
                if not parent or parent["conversation_id"] != conversation_id:
                    raise ValueError("Parent run must belong to the same conversation")
                newest = conn.execute("SELECT id FROM runs WHERE conversation_id=? ORDER BY created_at DESC,rowid DESC "
                                      "LIMIT 1", (conversation_id,)).fetchone()
                if newest and newest["id"] != parent_id:
                    newest_task = conn.execute("SELECT task_id FROM run_inputs WHERE run_id=?",
                                               (newest["id"],)).fetchone()
                    latest_task_run = conn.execute("SELECT run_id FROM run_inputs WHERE task_id=? "
                                                   "ORDER BY rowid DESC LIMIT 1", (task_id,)).fetchone() if task_id else None
                    if (not task_id or parent["task_id"] != task_id or
                            newest_task and newest_task["task_id"] == task_id or
                            not latest_task_run or latest_task_run["run_id"] != parent_id):
                        raise ValueError("Resume from the thread's latest run")
            if parent_id and config.get("allow_writes", True):
                # Any writable continuation must wait for an unresolved mutation in its own workspace.
                chain, cursor = [], parent_id
                while cursor and cursor not in chain:
                    chain.append(cursor)
                    row = conn.execute("SELECT parent_id,task_id FROM run_inputs WHERE run_id=?", (cursor,)).fetchone()
                    if row and row["task_id"] == task_id:
                        if conn.execute("SELECT 1 FROM run_steps WHERE run_id=? AND mutates=1 AND status NOT IN "
                                        "('succeeded','failed')", (cursor,)).fetchone():
                            raise ValueError("A previous action has an unknown outcome; inspect the workspace and "
                                             "resolve each step as applied or not applied before continuing")
                    cursor = row["parent_id"] if row else None
            if conn.execute("SELECT 1 FROM archived_conversations WHERE conversation_id=?",
                            (conversation_id,)).fetchone():
                raise ValueError("Restore the archived thread before starting a run")
            agent_context = (mode != "chat" or task_id or config.get("agent_profile")
                             or config.get("bound_agent") or config.get("agent_profiles"))
            if agent_context and conn.execute(
                    "SELECT 1 FROM runs r JOIN run_steps s ON s.run_id=r.id WHERE r.conversation_id=? "
                    "AND s.name='search_past_chats' AND json_extract(s.input,'$.scope')='user' LIMIT 1",
                    (conversation_id,)).fetchone():
                raise ValueError("Start a separate conversation; this conversation has used owner-wide chat history")
            occupied = conn.execute(
                "SELECT 1 FROM runs r LEFT JOIN run_inputs i ON r.id=i.run_id WHERE r.status='running' "
                "AND (r.conversation_id=? OR i.task_id=?)", (conversation_id, task_id)
            ).fetchone()
            if occupied:
                raise RunBusyError("A run is already active")
            if task_id:
                task = conn.execute("SELECT status FROM coding_tasks WHERE id=?", (task_id,)).fetchone()
                if not task or task["status"] != "open":
                    raise ValueError("Coding workspace is closed")
                last = conn.execute(
                    "SELECT run_id FROM run_inputs WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (task_id,)
                ).fetchone()
                if last and last["run_id"] != parent_id:
                    raise ValueError("Resume from this workspace's latest run")
            # Whoever continues a run uses up its plan, so it goes on once and stopping it can no longer miss.
            plan = conn.execute("DELETE FROM run_resumes WHERE run_id=? RETURNING reason", (parent_id,)).fetchall() if parent_id else []
            if planned and not plan:
                raise ValueError("The planned resume was cancelled")
            conn.execute("INSERT INTO runs VALUES (?, ?, ?, ?, 'running', NULL, ?, ?)",
                         (run_id, conversation_id, model, mode, now, now))
            conn.execute("INSERT INTO creation_order(kind,entity_id) VALUES ('run',?)", (run_id,))
            conn.execute("INSERT INTO run_inputs VALUES (?, ?, ?, ?, ?, ?)",
                         (run_id, provider, goal, encode(config), parent_id, task_id))
            if request_id:
                conn.execute("INSERT INTO run_requests VALUES (?, ?, ?, ?)",
                             (request_id, conversation_id, run_id, fingerprint))
            if not parent_id:
                conn.execute("INSERT INTO messages VALUES (?, ?, 'user', ?, NULL, ?)",
                             (str(uuid.uuid4()), conversation_id, goal, now))
            else:
                origin = conn.execute("SELECT r.mode, i.task_id, i.goal FROM runs r LEFT JOIN run_inputs i ON i.run_id=r.id "
                                      "WHERE r.id=?", (parent_id,)).fetchone()
                if origin and goal != origin["goal"]:
                    conn.execute("INSERT INTO messages VALUES (?, ?, 'user', ?, NULL, ?)",
                                 (str(uuid.uuid4()), conversation_id, goal, now))
                # A continuation keeps its parent's checklist (and each criterion's own check) only when it
                # works on the same task in the same mode and brings no checklist of its own.
                if (origin and origin["mode"] == mode and origin["task_id"] == task_id
                        and not config.get("criteria") and RunPolicy.for_run(mode, task_id, config).checklist):
                    conn.execute(
                        "INSERT INTO criteria(id,run_id,description,status,evidence,note,check_command) "
                        "SELECT lower(hex(randomblob(16))), ?, description, 'pending', NULL, NULL, check_command "
                        "FROM criteria WHERE run_id=? ORDER BY rowid", (run_id, parent_id)
                    )
            conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conversation_id))
            run_data = {"conversation_id": conversation_id, "mode": mode, "provider": provider,
                        "model": model, "parent_id": parent_id}
            if config.get("bound_agent"):
                run_data["agent"] = config["bound_agent"]
            if config.get("agent_profiles"):
                run_data["agents"] = [member["name"] for member in config["agent_profiles"]]
            if owner:
                # Claimed in the same transaction that creates the run, so no other worker's recovery
                # can see it running without an owner.
                conn.execute("INSERT INTO run_leases VALUES (?,?,?)", (run_id, owner, time.time() + LEASE_SECONDS))
            event(conn, run_id, "run_started", run_data, now)
            if planned:  # In the same step, so that a crash cannot hide a resume from the count that limits them.
                attempt, origin = 1, parent_id
                while conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind='auto_resumed'", (origin,)).fetchone():
                    attempt += 1
                    origin = conn.execute("SELECT parent_id FROM run_inputs WHERE run_id=?", (origin,)).fetchone()["parent_id"]
                event(conn, run_id, "auto_resumed", {"from": parent_id, "reason": plan[0]["reason"], "attempt": attempt}, now)
            if within:
                within(conn, run_id)
        self.store._transaction(insert)
        run = self.store.get_run(result["run_id"])
        return (run, result["created"]) if return_created else run

    def request_run(self, request_id, conversation_id, fingerprint):
        with self.store._connection() as conn:
            existing = conn.execute(
                "SELECT conversation_id,run_id,fingerprint FROM run_requests WHERE request_id=?",
                (request_id,)
            ).fetchone()
        if not existing:
            return None
        if existing["conversation_id"] != conversation_id or existing["fingerprint"] != fingerprint:
            raise ValueError("Run request ID was already used for a different request")
        return self.store.get_run(existing["run_id"])

    def finish(self, run_id, status, *, error=None, episode=None, only_if_lease_expired_at=None, resume_at=None,
               within=None):
        """Record how a run ended and return that status, or None when it had ended already. One that stopped with
        the server, or that has a ``resume_at`` time, is noted for automatic resume. One that someone asked to stop is
        cancelled, however it ended. ``within`` gets the connection, the status and the error, to write together with it."""
        now = _now()
        finished = []
        def finish(conn):
            nonlocal status, error, resume_at
            run = conn.execute("SELECT * FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone()
            if not run:
                return
            if only_if_lease_expired_at is not None and conn.execute(
                    "SELECT 1 FROM run_leases WHERE run_id=? AND expires_at > ?",
                    (run_id, only_if_lease_expired_at)).fetchone():
                return  # Renewed since recovery looked; its worker is alive.
            if status != "cancelled" and conn.execute(
                    "SELECT 1 FROM run_cancellations WHERE run_id=?", (run_id,)).fetchone():
                status, error, resume_at = "cancelled", None, None
                if only_if_lease_expired_at is not None:  # Its worker is gone. An overdue plan is only reported.
                    resume_at = 0
            finished.append(status)
            conn.execute("UPDATE runs SET status=?,error=?,updated_at=? WHERE id=?", (status, error, now, run_id))
            conn.execute("DELETE FROM run_leases WHERE run_id=?", (run_id,))
            if resume_at is not None or status == "interrupted":
                conn.execute("INSERT OR REPLACE INTO run_resumes VALUES (?,?,?)",
                             (run_id, time.time() if resume_at is None else resume_at, error or status))
            conn.execute("UPDATE run_steps SET status='unknown',finished_at=? WHERE run_id=? AND status='running'",
                         (now, run_id))
            if episode is not None and status == "completed":
                conn.execute(
                    "INSERT INTO episodes VALUES (?, ?, ?, ?, ?, 'unrated', ?, ?)",
                    (str(uuid.uuid4()), run_id, run["conversation_id"], *episode, now, now)
                )
            conn.execute("DELETE FROM run_cancellations WHERE run_id=?", (run_id,))
            event(conn, run_id, TERMINAL[status], {"status": status, **({"error": error} if error else {})}, now)
            if within:
                within(conn, status, error)
        self.store._transaction(finish)
        self.store._notify_run(run_id)
        return finished[0] if finished else None

    def recover(self, now=None, *, exclude_owner=None, exclude_runs=()):
        """Interrupt running runs whose worker is gone: no lease, or a lease that was not renewed.

        A run whose lease is still current belongs to a live worker sharing this database and is left alone.
        Each interruption re-checks the lease in its own transaction, so a renewal that lands after this
        scan wins. ``exclude_owner`` skips every run of that worker; ``exclude_runs`` skips the runs the caller
        is still executing, so its own runs whose task ended without recording a result are recovered too.
        """
        now = time.time() if now is None else now
        with self.store._connection() as conn:
            ids = [row["id"] for row in conn.execute(
                "SELECT r.id FROM runs r LEFT JOIN run_leases l ON l.run_id=r.id "
                "WHERE r.status='running' AND (l.run_id IS NULL OR l.expires_at <= ?) "
                "AND (l.owner IS NULL OR l.owner IS NOT ?)", (now, exclude_owner))]
        ids = [run_id for run_id in ids if run_id not in set(exclude_runs)]
        return sum(bool(self.finish(run_id, "interrupted", error="Process restarted",
                                    only_if_lease_expired_at=now)) for run_id in ids)

    def due_resumes(self):
        """Stopped runs whose resume time has come."""
        with self.store._connection() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM run_resumes WHERE resume_at <= ? ORDER BY resume_at", (time.time(),))]

    def resume_planned(self, run_id):
        """Whether Horizon is going to continue this stopped run."""
        with self.store._connection() as conn:
            return conn.execute("SELECT 1 FROM run_resumes WHERE run_id=?", (run_id,)).fetchone() is not None

    def clear_resume(self, run_id):
        """Forget a planned resume. Returns whether there was one."""
        return bool(self.store._transaction(
            lambda conn: conn.execute("DELETE FROM run_resumes WHERE run_id=?", (run_id,)).rowcount))

    def stop(self, run_id):
        """Ask whichever worker owns a running run to cancel it ("requested"), or forget that a stopped one was
        going to be resumed ("unplanned"). None when there was nothing to stop."""
        def stop(conn):
            if conn.execute("SELECT 1 FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone():
                conn.execute("INSERT OR IGNORE INTO run_cancellations VALUES (?,?)", (run_id, _now()))
                return "requested"
            return "unplanned" if conn.execute("DELETE FROM run_resumes WHERE run_id=?", (run_id,)).rowcount else None
        return self.store._transaction(stop)

    def renew(self, owner, seconds=LEASE_SECONDS, run_ids=None):
        """Extend this worker's leases on running runs (only ``run_ids`` when given, so a run whose task
        ended without recording a result is left to expire and be recovered). Returns the run ids still held
        and those whose cancellation was requested from another worker."""
        def renew(conn):
            only = "" if run_ids is None else f" AND run_id IN ({','.join('?' * len(run_ids))})"
            conn.execute("UPDATE run_leases SET expires_at=? WHERE owner=? AND run_id IN "
                         "(SELECT id FROM runs WHERE status='running')" + only,
                         (time.time() + seconds, owner, *(run_ids or ())))
            held = {row["run_id"] for row in conn.execute(
                "SELECT l.run_id FROM run_leases l JOIN runs r ON r.id=l.run_id "
                "WHERE l.owner=? AND r.status='running'", (owner,))}
            cancel = {row["run_id"] for row in conn.execute(
                "SELECT c.run_id FROM run_cancellations c JOIN run_leases l ON l.run_id=c.run_id WHERE l.owner=?",
                (owner,))}
            return held, cancel
        return self.store._transaction(renew)

    def uncertain_steps(self, run_id):
        """Mutating steps in this run's lineage whose outcome was never confirmed."""
        return [{"run_id": origin, "step_id": step["id"], "name": step["name"], "input": step["input"],
                 "started_at": step["started_at"]}
                for origin in self.task_lineage(run_id) for step in self.steps(origin)
                if step["mutates"] and step["status"] not in ("succeeded", "failed")]

    def resolve_step(self, run_id, step_id, outcome, note=""):
        """Record a person's inspection of a mutation whose outcome is unknown.

        ``applied`` marks it succeeded, so an identical call on resume reuses this receipt instead of
        repeating it. ``not_applied`` marks it failed, so resume may try it again.
        """
        if outcome not in ("applied", "not_applied"):
            raise ValueError("Outcome must be applied or not_applied")
        note = (note or "").strip()[:400]
        now = _now()
        def resolve(conn):
            step = conn.execute("SELECT s.*, r.status AS run_status FROM run_steps s JOIN runs r ON r.id=s.run_id "
                                "WHERE s.id=? AND s.run_id=?", (step_id, run_id)).fetchone()
            if not step:
                return None
            if step["run_status"] == "running":
                raise ValueError("Wait for the run to stop before resolving its steps")
            if not step["mutates"] or step["status"] in ("succeeded", "failed"):
                raise ValueError("Only an action with an unknown outcome can be resolved")
            result = {"resolution": outcome, "resolved_by": "user", **({"note": note} if note else {})}
            before = json.loads(step["result"]) if step["result"] else {}
            kept = {"changes": before["changes"]} if "changes" in before else {}  # A goal's check still has to look at them.
            conn.execute("UPDATE run_steps SET status=?,result=?,finished_at=? WHERE id=?",
                         ("succeeded" if outcome == "applied" else "failed", encode({**result, **kept}), now, step_id))
            if outcome == "applied" and step["name"] in ("apply_patch", "replace_text", "write_file", "run_command"):
                conn.execute("UPDATE criteria SET status='pending',evidence=NULL,"
                             "note='Workspace changed; verify again' WHERE run_id=? AND status='verified'", (run_id,))
            event(conn, run_id, "step_resolved", {"step_id": step_id, "name": step["name"], **result}, now)
            return {"step_id": step_id, "name": step["name"], **result}
        resolved = self.store._transaction(resolve)
        if resolved:
            self.store._notify_run(run_id)
        return resolved

    def inputs(self, run_id):
        with self.store._connection() as conn:
            row = conn.execute("SELECT * FROM run_inputs WHERE run_id=?", (run_id,)).fetchone()
        return {**dict(row), "config": json.loads(row["config"])} if row else None

    def conversation_model(self, conversation_id, *, connection=None):
        with (nullcontext(connection) if connection is not None else self.store._connection()) as conn:
            choice = conn.execute("SELECT provider,model FROM conversation_models WHERE conversation_id=?",
                                  (conversation_id,)).fetchone()
            if choice is None:
                choice = conn.execute(
                    "SELECT i.provider,r.model FROM runs r JOIN run_inputs i ON i.run_id=r.id "
                    "WHERE r.conversation_id=? AND i.provider NOT IN (?,?) ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1",
                    (conversation_id, CLAUDE, HERMES)).fetchone()  # Those two are programs, not models.
        return dict(choice) if choice else {}

    def set_conversation_model(self, conversation_id, choice):
        self.store._transaction(lambda conn: conn.execute(
            "INSERT INTO conversation_models VALUES (?,?,?) ON CONFLICT(conversation_id) "
            "DO UPDATE SET provider=excluded.provider, model=excluded.model",
            (conversation_id, choice["provider"], choice["model"])))

    def _lineage(self, run_id):
        """This run and those it continues, oldest first, each with its task."""
        found = {}
        with self.store._connection() as conn:
            while run_id and run_id not in found:
                row = conn.execute("SELECT parent_id,task_id FROM run_inputs WHERE run_id=?", (run_id,)).fetchone()
                found[run_id] = row["task_id"] if row else None
                run_id = row["parent_id"] if row else None
        return list(reversed(found.items()))

    def lineage(self, run_id):
        return [origin for origin, _ in self._lineage(run_id)]

    def task_lineage(self, run_id):
        """The run's lineage restricted to runs in the same workspace: other tasks' actions say nothing here."""
        runs = self._lineage(run_id)
        return [origin for origin, task in runs if task == runs[-1][1]]

    def latest_task_run(self, task_id):
        with self.store._connection() as conn:
            row = conn.execute("SELECT run_id FROM run_inputs WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                               (task_id,)).fetchone()
        return row["run_id"] if row else None

    def begin_step(self, run_id, kind, name, agent, data, *, mutates=False):
        step_id, now = str(uuid.uuid4()), _now()
        def insert(conn):
            # A worker that lost its run (recovered or cancelled elsewhere) must not record new actions.
            if not conn.execute("SELECT 1 FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone():
                raise RunInactive("This run is no longer active")
            if conn.execute("SELECT 1 FROM run_cancellations WHERE run_id=?", (run_id,)).fetchone():
                raise StopRequested("Someone asked to stop this run")
            conn.execute("INSERT INTO run_steps VALUES (?, ?, ?, ?, ?, 'running', ?, ?, NULL, ?, NULL)",
                         (step_id, run_id, kind, name, agent, int(mutates), encode(data), now))
        self.store._transaction(insert)
        return step_id

    def finish_step(self, step_id, status, result, *, artifact=None):
        def finish(conn):
            # Once a step's outcome was settled elsewhere (recovery marked it unknown, then a person may have
            # resolved it), a late write from the worker that lost the run must not overwrite it.
            if not conn.execute("UPDATE run_steps SET status=?,result=?,finished_at=? WHERE id=? AND status='running'",
                                (status, encode(result), _now(), step_id)).rowcount:
                raise RunInactive("This step's run stopped before the step finished")
            if artifact is not None:
                conn.execute("INSERT INTO run_artifacts VALUES (?, ?)", (step_id, encode(artifact)))
            if status == "succeeded":
                conn.execute("UPDATE criteria SET status='pending', evidence=NULL,note='Workspace changed; verify again' "
                             "WHERE status='verified' AND run_id=(SELECT run_id FROM run_steps WHERE id=? "
                             "AND name IN ('apply_patch','replace_text','write_file'))", (step_id,))
            step = conn.execute("SELECT run_id,name,input FROM run_steps WHERE id=?", (step_id,)).fetchone()
            if step["name"] == "run_verification":
                note = "New verification available; link the evidence" if status == "succeeded" else "Verification failed"
                for criterion in json.loads(step["input"]).get("criteria", []):
                    conn.execute("UPDATE criteria SET status='pending',evidence=NULL,note=? WHERE run_id=? AND id=?",
                                 (note, step["run_id"], criterion))
        self.store._transaction(finish)

    def steps(self, run_id):
        with self.store._connection() as conn:
            rows = conn.execute("SELECT * FROM run_steps WHERE run_id=? ORDER BY rowid", (run_id,))
            return [{**dict(row), "input": json.loads(row["input"]),
                     "result": json.loads(row["result"]) if row["result"] else None} for row in rows]

    def artifact(self, run_id, step_id, *, for_model=False):
        with self.store._connection() as conn:
            row = conn.execute("SELECT a.payload FROM run_artifacts a JOIN run_steps s ON s.id=a.step_id "
                               "WHERE s.run_id=? AND a.step_id=? "
                               "AND (?=0 OR s.name NOT IN ('load_skill','search_past_chats','remember_memory'))",
                               (run_id, step_id, for_model)).fetchone()
        return json.loads(row["payload"]) if row else None

    def criteria(self, run_id, digests=None):
        """The run's checklist. ``digests`` keeps each worktree's digest between calls that read many runs at once."""
        digests = {} if digests is None else digests
        with self.store._connection() as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM criteria WHERE run_id=? ORDER BY rowid", (run_id,))]
            inputs = conn.execute("SELECT task_id FROM run_inputs WHERE run_id=?", (run_id,)).fetchone()
            task = conn.execute("SELECT path FROM coding_tasks WHERE id=?", (inputs["task_id"],)).fetchone() \
                if inputs and inputs["task_id"] else None
            verified = any(row["status"] == "verified" for row in rows)
            receipts = {}
            if task and verified:
                for row in rows:
                    if row["status"] == "verified" and row.get("evidence"):
                        evidence = conn.execute("SELECT result FROM run_steps WHERE id=? AND run_id=?",
                                                (row["evidence"], run_id)).fetchone()
                        if evidence and evidence["result"]:
                            receipts[row["evidence"]] = json.loads(evidence["result"])
        current_digest = None
        if task and verified:
            if task["path"] not in digests:
                try:
                    digests[task["path"]] = worktree_digest(task["path"])
                except OSError:
                    digests[task["path"]] = None
            current_digest = digests[task["path"]]
        for row in rows:
            if row["status"] == "verified" and task:
                receipt = receipts.get(row.get("evidence")) or {}
                if (not current_digest or receipt.get("workspace_stable") is not True
                        or receipt.get("worktree_digest") != current_digest):
                    row["status"] = "stale"
                    row["note"] = "Workspace changed since verification; verify again"
            command = row.pop("check_command", None)
            row["check"] = json.loads(command) if command else None
        return rows

    def commitments(self, conversation_id, *, task_id=None, run_id=None, open_only=False, applicable=False):
        with self.store._connection() as conn:
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM conversation_commitments WHERE conversation_id=? ORDER BY created_at,rowid",
                (conversation_id,))]
        return [item for item in rows if (not open_only or item["status"] == "open")
                and (not (applicable or task_id is not None)
                     or item["task_id"] is None or item["task_id"] == task_id)
                and (run_id is None or item["run_id"] is None or item["run_id"] == run_id)]

    def add_commitment(self, conversation_id, text, *, task_id=None, run_id=None):
        ident, now = str(uuid.uuid4()), _now()
        def insert(conn):
            if not conn.execute("SELECT 1 FROM conversations WHERE id=?", (conversation_id,)).fetchone():
                return None
            conn.execute("INSERT INTO conversation_commitments VALUES (?,?,?,'open',?,?,?,?)",
                         (ident, conversation_id, text, task_id, run_id, now, now))
        self.store._transaction(insert)
        return self.commitment(conversation_id, ident)

    def commitment(self, conversation_id, commitment_id):
        with self.store._connection() as conn:
            row = conn.execute("SELECT * FROM conversation_commitments WHERE conversation_id=? AND id=?",
                               (conversation_id, commitment_id)).fetchone()
        return dict(row) if row else None

    def update_commitment(self, conversation_id, commitment_id, *, status=None, text=None):
        now = _now()
        def update(conn):
            row = conn.execute("SELECT * FROM conversation_commitments WHERE conversation_id=? AND id=?",
                               (conversation_id, commitment_id)).fetchone()
            if not row:
                return False
            conn.execute("UPDATE conversation_commitments SET status=?,text=?,updated_at=? WHERE id=?",
                         (status or row["status"], text if text is not None else row["text"], now, commitment_id))
            return True
        return self.store._transaction(update)

    def set_plan(self, run_id, items):
        """Save the checklist once. Items are descriptions or {"description", "check"} objects."""
        rows = []
        for item in items:
            if isinstance(item, dict):
                check = item.get("check")
                rows.append((uuid.uuid4().hex, run_id, item["description"], encode(check) if check else None))
            else:
                rows.append((uuid.uuid4().hex, run_id, item, None))
        def write(conn):
            if conn.execute("SELECT 1 FROM criteria WHERE run_id=?", (run_id,)).fetchone():
                return
            conn.executemany("INSERT INTO criteria(id,run_id,description,check_command) VALUES (?,?,?,?)", rows)
        self.store._transaction(write)

    def set_check(self, run_id, config):
        """Save the check a run settled on by itself, so its criteria, evidence and resumes all use the same one."""
        self.store._transaction(lambda conn: conn.execute(
            "UPDATE run_inputs SET config=? WHERE run_id=?", (encode(config), run_id)))

    def task_check(self, run_id, task_id):
        """The check and sandbox of the newest earlier run on this coding task that had a check, or None."""
        with self.store._connection() as conn:
            rows = conn.execute("SELECT config FROM run_inputs WHERE task_id=? AND run_id<>? ORDER BY rowid DESC",
                                (task_id, run_id)).fetchall()
        return next(({"verification": config["verification"],
                      **({"sandbox": config["sandbox"]} if config.get("sandbox") else {})}
                     for config in (json.loads(row["config"]) for row in rows) if config.get("verification")), None)

    def criterion_command(self, run_id, criterion):
        """The approved command that can prove a criterion: its own check, else the run's shared one."""
        if criterion.get("check"):
            return criterion["check"]
        return ((self.inputs(run_id) or {}).get("config") or {}).get("verification")

    def baseline(self, run_id):
        """The workspace as it was before this work began: its ``digest`` and the checks already ``passing``.

        A resumed run continues its parent's work, so it is judged from where that work began. The last check of a
        goal (goals.py) is judged from where the goal began. A follow-up with a new goal starts its own. None means nothing can be concluded: the run may not change files, or work was
        done before a baseline was recorded."""
        inputs = self.inputs(run_id)
        if not inputs or not inputs["task_id"] or not _may_edit(inputs["config"]):
            return None
        chain = [run_id]
        whole = inputs["config"].get("goal_id") if inputs["config"].get("goal_check") else None
        while inputs["parent_id"]:
            parent, run = self.inputs(inputs["parent_id"]), self.store.get_run(inputs["parent_id"])
            if not parent or not run or parent["task_id"] != inputs["task_id"]:
                break
            if (parent["config"].get("goal_id") != whole if whole
                    else run["status"] == "completed" or parent["goal"] != inputs["goal"]):
                break
            chain.append(inputs["parent_id"])
            inputs = parent
        for origin in reversed(chain):
            saved = self.store.events(origin, kind="workspace_baseline")
            if saved:
                return saved[0]["data"]
            if any(step["mutates"] for step in self.steps(origin)):
                return None
        return None

    def coverage(self, run_id, criteria=None):
        """Report which command can prove each criterion and what the latest evidence shows.

        ``criteria`` is a snapshot the caller has just read, since reading one hashes the worktree."""
        criteria = self.criteria(run_id) if criteria is None else criteria
        steps = {step["id"]: step for step in self.steps(run_id)}
        commands = [self.criterion_command(run_id, item) for item in criteria]
        sharing = {}
        for command in commands:
            if command:
                sharing[encode(command)] = sharing.get(encode(command), 0) + 1
        report, warnings = [], []
        run = self.store.get_run(run_id)
        inputs = self.inputs(run_id) or {}
        # Other runs prove criteria with ordinary tool receipts. Judged by the policy that gates completion.
        coding = bool(run) and RunPolicy.for_run(run["mode"], inputs.get("task_id"), inputs.get("config") or {}).verification
        passing = (self.baseline(run_id) or {}).get("passing", []) if coding else []
        for item, command in zip(criteria, commands):
            evidence = steps.get(item["evidence"]) if item.get("evidence") else None
            entry = {"criterion_id": item["id"], "description": item["description"], "status": item["status"],
                     "command": command, "own_check": bool(item.get("check")),
                     "shared_with": sharing.get(encode(command), 0) - 1 if command else 0,
                     "evidence": item.get("evidence"),
                     "evidence_command": (evidence["input"].get("command")
                                          or (self.artifact(run_id, evidence["id"]) or {}).get("argv")) if evidence else None,
                     "evidence_outcome": (evidence.get("result") or {}).get("outcome") if evidence else None}
            report.append(entry)
            if not coding:
                continue
            if not command:
                warnings.append({"criterion_id": item["id"], "warning": "no_check",
                                 "message": "No approved command can verify this criterion"})
            elif entry["shared_with"]:
                warnings.append({"criterion_id": item["id"], "warning": "shared_check",
                                 "message": "One command's exit status is the only evidence for this and "
                                            f"{entry['shared_with']} other criteria; give it its own check to "
                                            "prove it separately"})
            if command and command in passing:
                warnings.append({"criterion_id": item["id"], "warning": "already_passing", "message": ALREADY_PASSING})
        return {"criteria": report, "warnings": warnings}

    def check(self, run_id, criterion_id, step_id, note):
        """Mark a criterion verified by a receipt, if the worktree is still the one that receipt describes.

        Hashing a large worktree is slow, so it runs after the write lock is released and only for a valid
        request. An edit that lands while this waits for the lock is therefore seen, and the criterion goes back
        to what it was. criteria() compares the two on every read, so nothing reads it as verified meanwhile."""
        baseline = self.baseline(run_id) or {}
        pending = {}

        def update(conn):
            criterion = conn.execute("SELECT * FROM criteria WHERE id=? AND run_id=?",
                                     (criterion_id, run_id)).fetchone()
            if not criterion:
                return {"error": "Unknown criterion"}
            step = conn.execute(
                "SELECT rowid AS seq,* FROM run_steps WHERE id=? AND run_id=? AND status='succeeded'",
                (step_id, run_id)
            ).fetchone()
            inputs = conn.execute("SELECT r.mode, i.task_id, i.config FROM runs r JOIN run_inputs i ON i.run_id=r.id "
                                  "WHERE r.id=?", (run_id,)).fetchone()
            coding = RunPolicy.for_run(inputs["mode"], inputs["task_id"], json.loads(inputs["config"])).verification
            bound = bool(criterion["check_command"])
            if not step or step["kind"] != "tool" or ((coding or bound) and step["name"] != "run_verification"):
                return {"error": "Provide a successful verification step from this run" if coding
                        else "Provide a successful tool step from this run"}
            if coding and criterion_id not in json.loads(step["input"]).get("criteria", []):
                return {"error": "The verification step did not name this criterion"}
            if coding or bound:
                saved = dict(criterion)
                saved["check"] = json.loads(saved["check_command"]) if saved.get("check_command") else None
                if json.loads(step["input"]).get("command") != self.criterion_command(run_id, saved):
                    return {"error": "This step ran a different command from the check bound to this criterion"}
            if inputs["task_id"]:
                try:
                    receipt = json.loads(step["result"]) if step["result"] else {}
                except (ValueError, TypeError):
                    receipt = {}
                task = conn.execute("SELECT path FROM coding_tasks WHERE id=?", (inputs["task_id"],)).fetchone()
                if not task or receipt.get("workspace_stable") is not True or not receipt.get("worktree_digest"):
                    return {"error": "Workspace changed since verification; run it again"}
                pending.update(path=task["path"], digest=receipt["worktree_digest"],
                               previous=(criterion["status"], criterion["evidence"], criterion["note"]))
            newer = [row for row in conn.execute(
                "SELECT id,status,input FROM run_steps WHERE run_id=? AND rowid>? AND name='run_verification' "
                "ORDER BY rowid", (run_id, step["seq"])) if criterion_id in json.loads(row["input"]).get("criteria", [])
                     ] if coding else []
            if newer:
                # Named, because a small model otherwise resends the same step until it gives up.
                return {"error": "Use the most recent verification for this criterion" + (
                    f": step_id {newer[-1]['id']}" if newer[-1]["status"] == "succeeded"
                    else ". It did not pass, so fix the problem and run it again")}
            if conn.execute("SELECT 1 FROM run_steps WHERE run_id=? AND rowid>? AND status='succeeded' "
                            "AND name IN ('apply_patch','replace_text','write_file')", (run_id, step["seq"])).fetchone():
                return {"error": "Workspace changed after this verification; run it again"}
            if coding and pending and pending["digest"] == baseline.get("digest"):
                return {"error": NOTHING_CHANGED}
            conn.execute("UPDATE criteria SET status='verified',evidence=?,note=? WHERE id=?",
                         (step_id, note, criterion_id))
            return {"verified": criterion_id, "evidence": step_id,
                    **({"warning": ALREADY_PASSING + ". Compare your changes with every requirement"}
                       if coding and json.loads(step["input"]).get("command") in baseline.get("passing", []) else {})}
        result = self.store._transaction(update)
        if "error" in result or not pending:
            return result
        try:
            current = worktree_digest(pending["path"])
        except OSError:
            current = None
        if current == pending["digest"]:
            return result
        self.store._transaction(lambda conn: conn.execute(
            "UPDATE criteria SET status=?,evidence=?,note=? WHERE id=? AND status='verified' AND evidence=?",
            (*pending["previous"], criterion_id, step_id)))
        return {"error": "Workspace changed since verification; run it again"}

    def detail(self, run_id):
        run = self.store.get_run(run_id)
        if not run:
            return None
        criteria = self.criteria(run_id)
        return {"run": run, "inputs": self.inputs(run_id), "criteria": criteria,
                "coverage": self.coverage(run_id, criteria), "steps": self.steps(run_id)}
