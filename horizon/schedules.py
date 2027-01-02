"""Durable, owner-authorized schedules for ordinary Horizon runs and goals."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, Request

from .errors import RunBusyError
from .goals import MAX_GOAL_CHARS, USAGE_UNREAD, codex_wait
from .leads import HERMES, HORIZON, MAX_LEAD_TURNS
from .runtime_recovery import RESUME_WINDOW, auto_resume_enabled

log = logging.getLogger(__name__)
POLL_SECONDS = 5
MAX_SCHEDULES = 100
SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, content TEXT NOT NULL, cadence TEXT NOT NULL, hours INTEGER, zone TEXT NOT NULL,
    start_at REAL NOT NULL, due_at REAL, paused INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0, note TEXT, last_at REAL, last_id TEXT
);
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(due_at) WHERE paused=0;
"""


class ProviderDown(HTTPException):
    """Refused only because the provider did not answer just now. The same request can work later."""


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp is not None else None


def next_slot(job, now):
    due = job["due_at"]
    if job["cadence"] == "once":
        return None
    if now < due:
        return due  # Running a recurring job early does not move its cadence.
    if job["cadence"] == "interval":
        period = job["hours"] * 3600
        return due + (int((now - due) // period) + 1) * period
    zone = ZoneInfo(job["zone"])
    anchor = datetime.fromtimestamp(job["start_at"], zone)
    today = datetime.fromtimestamp(now, zone).date()
    day = max(today, datetime.fromtimestamp(due, zone).date() + timedelta(days=1))
    upcoming = datetime.combine(day, anchor.timetz())
    # Keep the original wall time after DST; a missing clock time moves forward by the gap that day.
    if upcoming.timestamp() <= now:
        upcoming += timedelta(days=1)
    return upcoming.timestamp()


def validate(data):
    if not isinstance(data, dict) or data.keys() - {"kind", "content", "cadence", "hours", "start_at", "timezone"}:
        raise HTTPException(422, "Unknown schedule field")
    kind, content = data.get("kind", "chat"), data.get("content")
    if kind not in ("chat", "lead", "goal"):
        raise HTTPException(422, "Choose a chat, lead chat or goal")
    limit = MAX_GOAL_CHARS if kind == "goal" else 100_000
    if not isinstance(content, str) or not content.strip() or len(content) > limit:
        raise HTTPException(422, f"Enter instructions of up to {limit:,} characters")
    cadence, hours, zone = data.get("cadence"), data.get("hours"), data.get("timezone", "UTC")
    if cadence not in ("once", "daily", "interval"):
        raise HTTPException(422, "Choose once, daily or an hourly interval")
    if cadence == "interval" and (type(hours) is not int or not 1 <= hours < 24):
        raise HTTPException(422, "Enter an interval between 1 and 23 hours")
    try:
        if not isinstance(zone, str) or len(zone) > 100:
            raise ValueError
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise HTTPException(422, "Use an IANA time zone such as America/New_York") from None
    try:
        start = datetime.fromisoformat(data.get("start_at"))
        if start.tzinfo is None or not 2000 <= start.year < 9999:
            raise ValueError
        due = start.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        raise HTTPException(422, "Use a start time with a UTC offset") from None
    if due <= time.time():
        raise HTTPException(422, "The first run must be in the future")
    return kind, content.strip(), cadence, hours if cadence == "interval" else None, zone, due


class Schedules:
    def __init__(self, store, *, leads, read_usage=None):
        self.store, self.leads, self.read_usage = store, leads, read_usage
        self.submit_run = self.submit_goal = None
        self.wake = asyncio.Event()
        with store._connection() as conn:
            conn.executescript(SCHEMA)

    @staticmethod
    def _has_table(conn, name):
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()

    def _kinds(self, conn, conversation_id):
        convo = self.store.get_conversation(conversation_id, connection=conn)
        if convo is None:
            raise HTTPException(404, "Conversation not found")
        if conn.execute("SELECT 1 FROM archived_conversations WHERE conversation_id=?", (conversation_id,)).fetchone():
            return ()
        if self._has_table(conn, "lead_threads") and conn.execute(
                "SELECT 1 FROM lead_threads WHERE conversation_id=?", (conversation_id,)).fetchone():
            return ()  # Only the lead can direct its own worker threads unattended.
        if self._has_table(conn, "lead_chats") and conn.execute(
                "SELECT 1 FROM lead_chats WHERE conversation_id=? AND enabled=1", (conversation_id,)).fetchone():
            return ("lead",) if self.leads is not None else ()
        return (("chat",) if convo["mode"] == "chat" else ()) + (
            ("goal",) if self.submit_goal and not convo["agents"] and convo["mode"] != "agent_room" else ())

    async def create(self, conversation_id, data, *, owner_authorized=False):
        """Create a schedule for the owner. Trusted server callers (e.g. Arc) must authorize intent first."""
        if owner_authorized is not True:
            raise HTTPException(403, "Scheduling requires the owner's approval")
        kind, content, cadence, hours, zone, due = validate(data)
        ident = str(uuid.uuid4())

        def insert(conn):
            if kind not in self._kinds(conn, conversation_id):
                raise HTTPException(422, "This conversation cannot run that kind of schedule")
            if conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0] >= MAX_SCHEDULES:
                raise HTTPException(422, f"Horizon can keep up to {MAX_SCHEDULES} schedules")
            conn.execute("INSERT INTO schedules(id,conversation_id,kind,content,cadence,hours,zone,start_at,due_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (ident, conversation_id, kind, content, cadence, hours, zone, due, due))
        self.store._transaction(insert)
        self.wake.set()
        return self.show(ident)

    @staticmethod
    def _view(conn, job):
        status = None
        if job["last_id"]:
            table = "goals" if job["kind"] == "goal" else "runs"
            row = conn.execute(f"SELECT status FROM {table} WHERE id=?", (job["last_id"],)).fetchone()
            status = row["status"] if row else None
            if job["kind"] != "goal" and status not in (None, "running", "completed"):  # It may have gone on since.
                row = conn.execute(
                    "WITH RECURSIVE later(id,goal) AS (SELECT run_id,goal FROM run_inputs WHERE run_id=? UNION "
                    "SELECT i.run_id,i.goal FROM runs r JOIN run_inputs i ON i.run_id=r.id JOIN later ON i.parent_id=later.id "
                    "AND i.goal=later.goal WHERE r.conversation_id=?) SELECT r.status FROM runs r JOIN later ON later.id=r.id "
                    "ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1", (job["last_id"], job["conversation_id"])).fetchone()
                status = row["status"] if row else status
        return {key: job[key] for key in ("id", "conversation_id", "kind", "content", "cadence", "hours", "revision", "note")} | {
            "timezone": job["zone"], "paused": bool(job["paused"]), "finished": job["due_at"] is None,
            "next_run_at": iso(max(job["due_at"], job["retry_at"])) if job["due_at"] is not None and not job["paused"] else None,
            "last_run_at": iso(job["last_at"]), "last_status": status,
            "last_run_id": job["last_id"] if job["kind"] != "goal" else None,
            "last_goal_id": job["last_id"] if job["kind"] == "goal" else None,
        }

    @staticmethod
    def _get(conn, ident):
        row = conn.execute("SELECT * FROM schedules WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise HTTPException(404, "Schedule not found")
        return row

    def show(self, ident):
        with self.store._connection() as conn:
            return self._view(conn, self._get(conn, ident))

    def list(self, conversation_id):
        with self.store._connection() as conn:
            conn.execute("BEGIN")
            kinds = self._kinds(conn, conversation_id)
            rows = conn.execute("SELECT * FROM schedules WHERE conversation_id=? ORDER BY rowid DESC", (conversation_id,))
            return {"kinds": kinds, "schedules": [self._view(conn, job) for job in rows]}

    @staticmethod
    def _fresh(job, revision):
        if job["revision"] != revision:
            raise HTTPException(409, "This schedule changed. Look at it again")

    async def change(self, ident, revision, action):
        if action == "run-now":
            with self.store._connection() as conn:
                job = self._get(conn, ident)
                self._fresh(job, revision)
                if job["due_at"] is None:
                    raise HTTPException(409, "This one-time schedule already ran")
            await self._dispatch(job)
        else:
            def change(conn):
                job = self._get(conn, ident)
                self._fresh(job, revision)
                if action == "delete":
                    conn.execute("DELETE FROM schedules WHERE id=?", (ident,))
                    return
                if job["due_at"] is None:
                    raise HTTPException(409, "This one-time schedule already ran")
                conn.execute("UPDATE schedules SET paused=?,note=NULL,retry_at=0,revision=revision+1 WHERE id=?",
                             (action == "pause", ident))
            self.store._transaction(change)
        self.wake.set()
        return None if action == "delete" else self.show(ident)

    async def check_usage(self, provider):
        if provider in ("codex", HERMES) and (note := await codex_wait(self.read_usage)):
            if provider != HERMES or note != USAGE_UNREAD:
                raise HTTPException(503, note)

    async def _dispatch(self, job):
        conversation_id, kind = job["conversation_id"], job["kind"]
        if ((kind == "goal" and self.submit_goal is None) or (kind == "lead" and self.leads is None)):
            raise HTTPException(503, "This Horizon server does not have that feature enabled")

        def check(conn, new_run_id=""):
            if kind not in self._kinds(conn, conversation_id):
                raise HTTPException(422, "This conversation no longer allows that kind of schedule")
            if self._has_table(conn, "goals") and conn.execute(
                    "SELECT 1 FROM goals WHERE conversation_id=? AND status IN ('active','waiting','paused')",
                    (conversation_id,)).fetchone():
                raise HTTPException(409, "Waiting for the current goal to finish or stop")
            if kind == "goal" and conn.execute(
                    "SELECT 1 FROM runs WHERE conversation_id=? AND status='running'", (conversation_id,)).fetchone():
                raise HTTPException(409, "Waiting for the conversation to become free")
            # A plan from before automatic resume was switched off holds nothing up. This start overtakes it, see ``attach``.
            if auto_resume_enabled() and conn.execute(
                    "SELECT 1 FROM run_resumes WHERE resume_at>? AND run_id=(SELECT id FROM runs "
                    "WHERE conversation_id=? AND id<>? ORDER BY created_at DESC,rowid DESC LIMIT 1)",
                    (time.time() - RESUME_WINDOW, conversation_id, new_run_id)).fetchone():
                raise HTTPException(409, "Waiting for the previous run's planned continuation")
            if kind == "lead":
                lead = conn.execute("SELECT * FROM lead_chats WHERE conversation_id=?", (conversation_id,)).fetchone()
                if lead["turns"] >= MAX_LEAD_TURNS:
                    raise HTTPException(409, "This lead reached its unattended turn limit. Write to it to continue")
                if conn.execute("SELECT 1 FROM lead_workers WHERE worker=? AND hold_until>?",
                                (lead["leader"], time.time())).fetchone():
                    raise HTTPException(503, "Waiting for the lead's usage limit to reset")
                # A new turn would take the place of a message that the lead still has to answer: one that was put back,
                # or one in a program's run that a restart cut off and that is about to be put back.
                latest = conn.execute(
                    "SELECT r.id,r.status,i.config FROM runs r JOIN run_inputs i ON i.run_id=r.id WHERE r.conversation_id=? "
                    "AND r.id<>? ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1", (conversation_id, new_run_id)).fetchone()
                cut_off = (latest and lead["leader"] != HORIZON and latest["status"] == "interrupted"
                           and latest["id"] != lead["again_run"] and "worker_seconds" in json.loads(latest["config"]))
                if lead["again"] is not None or cut_off:
                    raise HTTPException(409, "Waiting for the lead to answer an earlier message")
                return lead["leader"]

        with self.store._connection() as conn:
            leader = check(conn)

        def record(conn, run_id):
            # The run/goal and the consumed slot commit together. A losing server rolls its new run back.
            current = self._get(conn, job["id"])
            self._fresh(current, job["revision"])
            now = time.time()
            conn.execute("UPDATE schedules SET due_at=?,last_at=?,last_id=?,note=NULL,retry_at=0,revision=revision+1 WHERE id=?",
                         (next_slot(job, now), now, run_id, job["id"]))

        def attach(conn, run_id):
            if check(conn, run_id if kind != "goal" else "") != leader:
                raise HTTPException(409, "The lead changed while the schedule was starting")
            if not auto_resume_enabled():  # Switched on again, it must not go on behind newer work. At 0 it is only reported.
                conn.execute("UPDATE run_resumes SET resume_at=0 WHERE run_id IN (SELECT id FROM runs WHERE conversation_id=? "
                             "AND id<>?)", (conversation_id, run_id))
            record(conn, run_id)

        if kind == "goal":
            await self.submit_goal(conversation_id, job["content"], attach, self.check_usage)
        else:
            await self.submit_run(conversation_id, job["content"], attach, self.check_usage, leader, job["cadence"])

    async def run(self):
        while True:
            self.wake.clear()
            try:
                if await self.dispatch_due():
                    continue
            except Exception as exc:
                log.warning("Schedule check failed (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), POLL_SECONDS)
            except TimeoutError:
                pass

    async def dispatch_due(self):
        with self.store._connection() as conn:
            now = time.time()
            job = conn.execute("SELECT * FROM schedules WHERE paused=0 AND due_at<=? AND retry_at<=? "
                               "AND (kind<>'goal' OR ?) AND (kind<>'lead' OR ?) ORDER BY due_at,rowid LIMIT 1",
                               (now, now, self.submit_goal is not None, self.leads is not None)).fetchone()
        if job is None:
            return False
        try:
            await self._dispatch(job)
        except (HTTPException, RunBusyError) as exc:
            code, note = ((exc.status_code, exc.detail) if isinstance(exc, HTTPException)
                          else (409, "Waiting for the conversation to become free"))
            pause = code < 500 and code != 409 and not isinstance(exc, ProviderDown)
            self._defer(job, note, pause, 15 if code == 409 else 300)
        except Exception as exc:
            log.warning("Could not dispatch schedule %s (%s)", job["id"], type(exc).__name__)
            self._defer(job, "Could not start. Horizon will try again", False, 300)
        return True

    def _defer(self, job, note, paused, seconds):
        self.store._transaction(lambda conn: conn.execute(
            "UPDATE schedules SET retry_at=?,note=?,paused=?,revision=revision+1 WHERE id=? AND revision=?",
            (time.time() + seconds, note, paused, job["id"], job["revision"])))


def install(app, schedules, guard, body, valid_id):
    @app.get("/api/conversations/{conversation_id}/schedules")
    def list_schedules(conversation_id: str):
        return schedules.list(valid_id(conversation_id))

    @app.post("/api/conversations/{conversation_id}/schedules")
    async def create_schedule(conversation_id: str, request: Request):
        guard(request)
        return {"schedule": await schedules.create(valid_id(conversation_id), await body(request), owner_authorized=True)}

    @app.post("/api/schedules/{schedule_id}/{action}")
    async def change_schedule(schedule_id: str, action: str, request: Request):
        guard(request)
        if action not in ("pause", "resume", "run-now", "delete"):
            raise HTTPException(404, "Unknown schedule action")
        data = await body(request)
        if data.keys() != {"revision"} or type(data["revision"]) is not int:
            raise HTTPException(422, "Supply the schedule revision")
        return {"schedule": await schedules.change(valid_id(schedule_id), data["revision"], action)}
