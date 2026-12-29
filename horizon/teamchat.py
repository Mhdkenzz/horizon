"""Team chat: one shared room that shows what every working agent does, and where the owner and the agents write.

An agent is a conversation that does work: a goal, a thread of a lead chat, a lead with threads, code work, or a chat
once it uses tools. The keeper, a background worker of the server, reads how each stands from what Horizon saves
anyway and posts every change, so a status costs no model call and no agent can forget it.

A message to an agent that is working reaches it before its next step. One that is not working gets the owner's
message as its next turn in its own conversation, while other agents get a short answer from what it knows
(teamtalk.py). Everything is saved, so nothing is lost in a restart.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, Request

from . import leads as lead_work
from .common import switched_on, utc_stamp
from .errors import RunBusyError
from .leadtools import READ_ROOM
from .memory import UNTRUSTED_TOOLS
from .replies import json_reply
from .runtime_support import _safe_error, _sanitize_text
from .store import _now

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS team_room (
    id INTEGER PRIMARY KEY CHECK(id=1), since TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_agents (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE, worker TEXT NOT NULL, kind TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT NOT NULL, mark TEXT NOT NULL,
    seen INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
    sender TEXT REFERENCES conversations(id) ON DELETE SET NULL, sender_name TEXT NOT NULL,
    target TEXT REFERENCES conversations(id) ON DELETE SET NULL, target_name TEXT,
    status TEXT, text TEXT NOT NULL, web INTEGER NOT NULL DEFAULT 0,  -- web: a web page may have shaped the text.
    waiting INTEGER NOT NULL DEFAULT 0, hold_until REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_pause (id INTEGER PRIMARY KEY CHECK(id=1), since TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS team_web (  -- Conversations that read a message a web page may have shaped.
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS team_asked (  -- Runs that answer the owner's message here. Their reply goes to the room as well.
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE, posted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS team_messages_waiting ON team_messages(target) WHERE waiting=1;
"""

OWNER = "You"
EVERYONE = "everyone"
THE_USER = "the user"  # How the owner is called towards agents.
RESERVED = (OWNER.casefold(), EVERYONE, THE_USER)
ACTIVE = ("working", "queued")
QUIET_TOOLS = ("load_skill", "tool_status", "read_artifact", READ_ROOM)  # A chat that uses only these does no work.
MAX_MESSAGE_CHARS = 4_000
NAME_CHARS = 48
DETAIL_CHARS = 300
PAGE = 100
SHOWN_AGENTS = 60
POLL_SECONDS = 1.0
OVERLAP_SECONDS = 5  # Changes saved while the last look was under way are looked at again.
CLAIM_SECONDS = 60


def enabled() -> bool:
    return switched_on("HORIZON_TEAM_CHAT")


def _brief(text: Any, limit: int = DETAIL_CHARS) -> str:
    """The start of a text on one line, cut at a word."""
    line = _sanitize_text(" ".join(str(text or "").split()))
    return line if len(line) <= limit else line[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _gist(report: Any) -> str:
    """A report without its tables, code blocks and headings, which make no sense on one line."""
    text = re.sub(r"^\s*(```|~~~).*?(^\s*\1.*?$|\Z)", "", str(report or ""), flags=re.M | re.S)
    return "\n".join(line for line in text.splitlines() if not re.match(r"\s*(\||#{1,6}\s)", line)).strip() or str(report or "")


class NobodyWorksError(ValueError):
    """A message to everyone that no agent would read."""


def _name(title: str) -> str:
    """A title as a name that works after an @."""
    name = " ".join(re.sub(r"[@:\n]", " ", _sanitize_text(title)).split())
    name = name if len(name) <= NAME_CHARS else name[:NAME_CHARS].rsplit(" ", 1)[0]
    return name.rstrip(" .,;") or "Chat"


class TeamChat:
    """The saved room: its agents, its messages, and what still has to reach whom."""

    def __init__(self, store: Any, runtime: Any):
        self.store, self.runtime = store, runtime
        self.wake = lambda: None  # The keeper's, once it runs.
        with store._connection() as conn:
            conn.executescript(SCHEMA)
        # Work from before the room existed stays out of it.
        self._write("INSERT OR IGNORE INTO team_room(id,since) VALUES (1,?)", (_now(),))
        self.since = self._rows("SELECT since FROM team_room")[0]["since"]

    def _rows(self, sql: str, arguments=()) -> list[dict[str, Any]]:
        with self.store._connection() as conn:
            return [dict(row) for row in conn.execute(sql, arguments)]

    def _write(self, sql: str, arguments=()) -> int:
        return self.store._transaction(lambda conn: conn.execute(sql, arguments).rowcount)

    # Agents

    def agent(self, conversation_id: str) -> dict[str, Any] | None:
        rows = self._rows("SELECT * FROM team_agents WHERE conversation_id=?", (conversation_id,))
        return rows[0] if rows else None

    def agents(self, limit: int = SHOWN_AGENTS) -> list[dict[str, Any]]:
        """Those that work or need the owner first, then the latest."""
        return self._rows("SELECT * FROM team_agents a WHERE NOT EXISTS (SELECT 1 FROM archived_conversations x "
                          "WHERE x.conversation_id=a.conversation_id) ORDER BY status='needs_you' DESC,status IN ('working','queued') DESC,"
                          "updated_at DESC LIMIT ?", (limit,))

    def _add(self, conn, conversation_id: str, title: str, state: dict[str, str]) -> dict[str, Any]:
        """A new agent, under a name nobody else has."""
        base, number = _name(title), 1
        while True:
            name = base if number == 1 else f"{base} {number}"
            if name.casefold() not in RESERVED and not conn.execute(
                    "SELECT 1 FROM team_agents WHERE name=?", (name,)).fetchone():
                break
            number += 1
        # What was said before it came is not addressed to it.
        conn.execute("INSERT INTO team_agents(conversation_id,name,worker,kind,status,detail,mark,seen,updated_at) "
                     "VALUES (?,?,?,?,'','','',(SELECT coalesce(max(id),0) FROM team_messages),?)",
                     (conversation_id, name, state["worker"], state["kind"], _now()))
        return dict(conn.execute("SELECT * FROM team_agents WHERE conversation_id=?", (conversation_id,)).fetchone())

    def _state(self, conversation_id: str) -> dict[str, str] | None:
        """How a conversation's work stands now, or None when it does no work. ``mark`` tells one piece of work from
        the next, so that two results in a row are both posted."""
        leads, goals, ledger = self.runtime.leads, self.runtime.goals, self.runtime.ledger

        def state(kind, status, detail, mark, worker=lead_work.HORIZON):
            return {"kind": kind, "status": status, "detail": _brief(detail), "mark": mark, "worker": worker}

        run = self.store.latest_run(conversation_id)
        if leads is not None:
            if lead := leads.lead(conversation_id):
                threads = leads.threads(conversation_id)
                if not threads:
                    return None
                working = [item["title"] for item in threads if item["status"] in lead_work.OPEN]
                status, detail = ("working", f"Leading: {', '.join(working)}") if working else ("done", "All its threads have ended.")
                return state("lead", status, detail, "", lead["leader"])
            if thread := leads.thread_in(conversation_id):
                status, mark = thread["status"], run["id"] if run else ""
                if status in lead_work.OPEN:
                    return state("thread", status, thread["message"] or (leads.task_of(mark) if mark else thread["title"]), mark, thread["worker"])
                if status == "review":
                    return state("thread", "done", f"{_brief(_gist(thread['report']), 200)} Its changes wait for your review.", mark, thread["worker"])
                return state("thread", status, thread["question"] or _gist(thread["report"]), mark, thread["worker"])
        if run is None or run["created_at"] < self.since:
            run = None
        inputs = (ledger.inputs(run["id"]) if run else None) or {"config": {}, "goal": "", "task_id": None}
        if goals is not None:
            found = self._rows("SELECT * FROM goals WHERE conversation_id=? AND updated_at>=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                               (conversation_id, self.since))
            # An ordinary run after the goal ended is new work of its own.
            if found and (found[0]["status"] in ("active", "waiting", "paused") or run is None
                          or inputs["config"].get("goal_id") == found[0]["id"] or run["created_at"] <= found[0]["updated_at"]):
                goal = found[0]
                status = {"active": "working", "waiting": "needs_you"}.get(goal["status"], goal["status"])
                detail = {"working": goal["text"], "needs_you": goal["question"], "done": _gist(goal["result"])}.get(status)
                return state("goal", status, detail or goal["text"], goal["id"])
        if run is None:
            return None
        coding = bool(inputs["task_id"])
        if not coding and not self._used_tools(run["id"]):
            return None
        kind = "code" if coding else "chat"
        if run["status"] == "running" or (run["status"] != "completed" and self.runtime.auto_resume is not None
                                          and ledger.resume_planned(run["id"])):
            return state(kind, "working", inputs["goal"], run["id"])
        if run["status"] == "completed":
            if asked := [event["data"].get("question") for event in self.store.events(run["id"], kind="owner_question")]:
                return state(kind, "needs_you", asked[-1], run["id"])
            report = _gist(self._report(run["id"])) or inputs["goal"]
            waits = coding and (self.runtime.workspaces.task(inputs["task_id"]) or {}).get("status") == "open"
            return state(kind, "done", f"{_brief(report, 200)} Its changes wait for your review." if waits else report, run["id"])
        if run["status"] == "cancelled":
            return state(kind, "stopped", inputs["goal"], run["id"])
        return state(kind, "failed", run["error"] or run["status"], run["id"])

    def _used_tools(self, run_id: str) -> bool:
        marks = ",".join("?" for _ in QUIET_TOOLS)
        return bool(self._rows(f"SELECT 1 FROM run_steps WHERE run_id=? AND kind='tool' AND name NOT IN ({marks}) LIMIT 1",
                               (run_id, *QUIET_TOOLS)))

    def _report(self, run_id: str) -> str:
        return next((str(event["data"].get("content") or "") for event in reversed(self.store.events(run_id, kind="message"))
                     if event["data"].get("role") == "assistant" and not event["data"].get("tool_calls")
                     and not str(event["data"].get("agent") or "").startswith("helper ")), "")

    def from_web(self, conversation_id: str) -> bool:
        """Whether a web page may have shaped what this agent says."""
        # Claude Code and Hermes read the web with tools of their own when they work outside a repository. Email and
        # GitHub text that Horizon watches comes from outside as well.
        return self.store.conversation_used_tools(conversation_id, UNTRUSTED_TOOLS) or self.read_web(conversation_id) or bool(
            self._rows("SELECT 1 FROM messages WHERE conversation_id=? AND role='reference' LIMIT 1", (conversation_id,))) or (
            self.runtime.leads is not None and bool(self._rows(
                "SELECT 1 FROM lead_threads WHERE conversation_id=? AND worker!=? AND task_id IS NULL",
                (conversation_id, lead_work.HORIZON))))

    def read_web(self, conversation_id: str) -> bool:
        """Whether the agent read a message here that a web page may have shaped."""
        return bool(self._rows("SELECT 1 FROM team_web WHERE conversation_id=?", (conversation_id,)))

    @staticmethod
    def _has_read(conn, conversation_id: str, items: list[dict[str, Any]]) -> None:
        if any(item["web"] and item["sender"] != conversation_id for item in items):
            conn.execute("INSERT OR IGNORE INTO team_web VALUES (?)", (conversation_id,))

    def look(self, conversation_id: str) -> None:
        """Post how an agent stands if that has changed. Several servers can look; one of them posts."""
        state = self._state(conversation_id)
        if state is None:
            return
        web = int(self.from_web(conversation_id))
        title = (self.store.get_conversation(conversation_id) or {}).get("title") or ""
        if title in ("", "New conversation"):
            title = state["detail"]

        def write(conn):
            row = conn.execute("SELECT * FROM team_agents WHERE conversation_id=?", (conversation_id,)).fetchone()
            agent = dict(row) if row else self._add(conn, conversation_id, title, state)
            news = state["status"] != agent["status"] or (state["mark"] != agent["mark"] and state["status"] not in ACTIVE)
            if not news and all(state[key] == agent[key] for key in ("detail", "mark", "kind", "worker")):
                return
            conn.execute("UPDATE team_agents SET worker=?,kind=?,status=?,detail=?,mark=?,updated_at=? WHERE conversation_id=?",
                         (state["worker"], state["kind"], state["status"], state["detail"], state["mark"],
                          _now() if news else agent["updated_at"], conversation_id))
            # What a chat replies to the owner's message here is posted as a message, so its end is not posted again.
            replied = state["kind"] == "chat" and state["status"] in ("done", "failed") and conn.execute(
                "SELECT 1 FROM team_asked WHERE run_id=?", (state["mark"],)).fetchone()
            if news and state["status"] != "queued" and not replied:  # Waiting for a place shows on the agent and is no news.
                self._insert(conn, "status", conversation_id, agent["name"], state["detail"], status=state["status"], web=web)
        self.store._transaction(write)

    def changed_since(self, stamp: str) -> list[str]:
        """Conversations whose work may have changed."""
        parts = ["SELECT conversation_id FROM runs WHERE (updated_at>=:stamp AND created_at>=:since) OR status='running'",
                 "SELECT conversation_id FROM team_agents WHERE status IN ('working','queued')"]
        if self.runtime.leads is not None:
            parts += [f"SELECT {column} FROM lead_threads WHERE updated_at>=:stamp AND updated_at>=:since"
                      for column in ("conversation_id", "lead_id")]
        if self.runtime.goals is not None:
            parts.append("SELECT conversation_id FROM goals WHERE updated_at>=:stamp AND updated_at>=:since")
        return [row["conversation_id"] for row in self._rows(" UNION ".join(parts), {"stamp": stamp, "since": self.since})]

    # Messages

    @staticmethod
    def _insert(conn, kind: str, sender: str | None, sender_name: str, text: str, *, target: dict[str, Any] | None = None,
                status: str | None = None, web: int = 0) -> int:
        return conn.execute(
            "INSERT INTO team_messages(kind,sender,sender_name,target,target_name,status,text,web,waiting,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (kind, sender, sender_name, target and target["conversation_id"], target and target["name"], status, text, web,
             int(target is not None), _now())).lastrowid

    def messages(self, *, before: int | None = None, limit: int = PAGE) -> list[dict[str, Any]]:
        """The latest messages, oldest first."""
        return self._rows("SELECT * FROM team_messages WHERE id<? ORDER BY id DESC LIMIT ?",
                          (before or 2**62, limit))[::-1]

    @property
    def paused(self) -> bool:
        return bool(self._rows("SELECT 1 FROM team_pause"))

    def pause(self, on: bool) -> None:
        """Stop the agents from writing to each other, or let them again. The owner can always write."""
        if on:
            self._write("INSERT OR IGNORE INTO team_pause VALUES (1,?)", (_now(),))
        else:
            self._write("DELETE FROM team_pause")
        self.wake()

    def write(self, text: str, to: str | None = None) -> dict[str, Any]:
        """The owner's message to one agent, or to everyone who is working."""
        text = text.strip() if isinstance(text, str) else ""
        if not 1 <= len(text) <= MAX_MESSAGE_CHARS:
            raise ValueError(f"A message needs 1 to {MAX_MESSAGE_CHARS} characters")
        target = self.agent(to) if to else None
        if to and target is None:
            raise ValueError("This agent is not in the team chat")
        # A lead does not read along, so it does not count.
        if target is None and not self._rows("SELECT 1 FROM team_agents WHERE status IN ('working','queued') AND kind!='lead' LIMIT 1"):
            raise NobodyWorksError("Nobody is working right now, so nobody would read this. Pick an agent with @")
        ident = self.store._transaction(lambda conn: self._insert(conn, "message", None, OWNER, text, target=target))
        self.wake()
        return self._rows("SELECT * FROM team_messages WHERE id=?", (ident,))[0]

    # A message to everyone is for those who work when it is written. updated_at says since when an agent does.
    _UNREAD = ("FROM team_messages m JOIN team_agents a ON a.conversation_id=? WHERE m.kind='message' AND m.sender IS NOT a.conversation_id "
               "AND ((m.target=a.conversation_id AND m.waiting=1) OR (m.target_name IS NULL AND m.id>a.seen "
               "AND a.status IN ('working','queued') AND m.created_at>=a.updated_at))")

    def unread(self, conversation_id: str) -> bool:
        return bool(self._rows(f"SELECT 1 {self._UNREAD} LIMIT 1", (conversation_id,)))

    def news(self, conversation_id: str, within=None) -> list[dict[str, Any]]:
        """What an agent in the middle of its work has not read yet. It counts as read from now on. ``within`` saves
        what belongs to that in the same step."""
        def take(conn):
            found = [dict(row) for row in conn.execute(f"SELECT m.* {self._UNREAD} ORDER BY m.id", (conversation_id,))]
            if found:
                conn.execute("UPDATE team_agents SET seen=max(seen,?) WHERE conversation_id=?", (found[-1]["id"], conversation_id))
                self._delivered(conn, found)
                self._has_read(conn, conversation_id, found)
                if within:
                    within(conn, found)
            return found
        # Almost every look finds nothing, and that must not take the database's write lock.
        return self.store._transaction(take) if self.unread(conversation_id) else []

    # Messages to agents that are not working

    def busy(self, conversation_id: str) -> bool:
        """Whether an agent is working or about to go on by itself. It then reads its messages while it works."""
        latest = self.store.latest_run(conversation_id)
        if latest and (latest["status"] == "running" or (
                self.runtime.auto_resume is not None and self.runtime.ledger.resume_planned(latest["id"]))):
            return True
        if self.runtime.leads is not None and (thread := self.runtime.leads.thread_in(conversation_id)):
            if thread["status"] in lead_work.OPEN:
                return True
        goal = self.runtime.goals.open_in(conversation_id) if self.runtime.goals is not None else None
        return bool(goal and goal["status"] == "active")

    def due(self) -> dict[str, list[dict[str, Any]]]:
        """Messages that wait for agents, by agent."""
        found: dict[str, list[dict[str, Any]]] = {}
        for item in self._rows("SELECT m.* FROM team_messages m WHERE waiting=1 AND target IS NOT NULL AND hold_until<=? ORDER BY id", (time.time(),)):
            found.setdefault(item["target"], []).append(item)
        return found

    def claim(self, items: list[dict[str, Any]], seconds: float = CLAIM_SECONDS) -> bool:
        """Take messages on, so that no other server does. They come back if this one stops before they are done."""
        marks = ",".join("?" for _ in items)

        def take(conn):
            ids = [item["id"] for item in items]
            if conn.execute(f"SELECT count(*) FROM team_messages WHERE id IN ({marks}) AND waiting=1 AND hold_until<=?",
                            (*ids, time.time())).fetchone()[0] != len(ids):
                return False
            conn.execute(f"UPDATE team_messages SET hold_until=? WHERE id IN ({marks})", (time.time() + seconds, *ids))
            return True
        return self.store._transaction(take)

    @staticmethod
    def _delivered(conn, items: list[dict[str, Any]]) -> None:
        conn.executemany("UPDATE team_messages SET waiting=0 WHERE id=?", [(item["id"],) for item in items])

    def hold(self, items: list[dict[str, Any]], seconds: float) -> None:
        self.store._transaction(lambda conn: conn.executemany(
            "UPDATE team_messages SET hold_until=? WHERE id=?", [(time.time() + seconds, item["id"]) for item in items]))

    def refuse(self, conversation_id: str, items: list[dict[str, Any]], reason: str) -> None:
        """Say in the room why a message did not reach its agent."""
        def write(conn):
            self._delivered(conn, items)
            self._insert(conn, "status", conversation_id, items[0]["target_name"], f"Could not take your message: {reason}", status="refused")
        self.store._transaction(write)

    def hand_over(self, conversation_id: str, items: list[dict[str, Any]]) -> None:
        """Give an agent that is not working the owner's messages as its next turn. Runs on the event loop."""
        text, runtime = "\n\n".join(item["text"] for item in items), self.runtime
        leads, goals = runtime.leads, runtime.goals

        def within(*others):
            def write(conn, run_id):
                for other in others:
                    other(conn, run_id)
                conn.execute("INSERT INTO team_asked(run_id) VALUES (?)", (run_id,))
                self._delivered(conn, items)
            return write
        conversation = self.store.get_conversation(conversation_id) or {}
        if leads is not None and (lead := leads.lead(conversation_id)):
            turn = leads.lead_turn(conversation_id, owner=True)
            turn = turn._replace(begin=within(turn.begin))
            leads.turn(lead, text, turn)
            return
        goal = goals.open_in(conversation_id) if goals is not None else None
        if goal:
            if goal["waiting_for"] == "access":
                raise ValueError("It asks for access. Allow or refuse that in Workspace → Tasks")
            if goals.answer(goal, text) is None:
                raise RunBusyError("The goal changed meanwhile")
        elif leads is not None and (thread := leads.thread_in(conversation_id)):
            leads.send(thread, text)
        else:
            latest = self.store.latest_run(conversation_id)
            if latest is None or conversation.get("agents") or conversation.get("mode") == "agent_room":
                raise ValueError("Open its chat to write to it")
            inputs = runtime.ledger.inputs(latest["id"])
            task_id, before = inputs["task_id"], inputs["config"]
            keep = ("agent_profile", "instructions", "skills_deny", "origin_conversation", "origin_repository", "verification", "sandbox")
            config = {key: before[key] for key in (*keep, *(() if before.get("goal_id") else ("tools_allow",))) if key in before}
            # What the owner turned off for this chat's last message stays off. What a room message says is no memory.
            config.update({key: False for key in ("allow_web", "allow_writes") if before.get(key) is False}, automatic=True)
            runtime.start(conversation_id, text, model=latest["model"], provider_id=inputs["provider"],
                          mode="coding" if task_id else "chat", config=config, task_id=task_id,
                          parent_id=runtime.ledger.latest_task_run(task_id) if task_id else None, within=within())
            return
        self.store._transaction(lambda conn: self._delivered(conn, items))

    def reply(self) -> None:
        """Post what agents answered to the owner's messages. The rest of their work shows as their status."""
        for row in self._rows("SELECT a.run_id,r.conversation_id FROM team_asked a JOIN runs r ON r.id=a.run_id "
                              "WHERE a.posted=0 AND r.status!='running'"):
            asked, conversation_id = row["run_id"], row["conversation_id"]
            if self.runtime.auto_resume is not None and self.runtime.ledger.resume_planned(asked):
                continue
            agent, run = self.agent(conversation_id), self.store.get_run(asked)
            if run["status"] != "completed":  # It may have been continued in another run.
                run = self.store.latest_run(conversation_id)
                if run["status"] == "running":
                    continue
            text = _sanitize_text(self._report(run["id"])).strip() if run["status"] == "completed" else ""
            question = bool(self.store.events(run["id"], kind="owner_question"))  # Its status shows the question already.
            web = int(self.from_web(conversation_id))

            def write(conn):
                # Several servers can come here; one of them posts.
                if not conn.execute("UPDATE team_asked SET posted=1 WHERE run_id=? AND posted=0", (asked,)).rowcount or agent is None or question:
                    return
                if text:
                    short = text if len(text) <= MAX_MESSAGE_CHARS else text[:MAX_MESSAGE_CHARS - 1] + "…"
                    conn.execute("INSERT INTO team_messages(kind,sender,sender_name,target_name,text,web,created_at) VALUES ('message',?,?,?,?,?,?)",
                                 (conversation_id, agent["name"], OWNER, short, web, _now()))
                else:
                    self._insert(conn, "status", conversation_id, agent["name"], _brief(
                        f"Did not answer your message: {run['error'] or 'open its chat to see why'}"), status="failed", web=web)
            self.store._transaction(write)

    def describe(self) -> dict[str, Any]:
        agents = self.agents()
        return {"paused": self.paused, "agents": [{**{key: item[key] for key in ("conversation_id", "name", "kind", "status", "detail", "updated_at")},
                            "worker": lead_work.NAMES.get(item["worker"], item["worker"])} for item in agents]}


class Keeper:
    """The server's background worker that posts how agents stand and passes messages on."""

    def __init__(self, room: TeamChat, answers: Any):
        self.room, self.answers = room, answers  # Who has agents that are not working answer each other.
        self._wake = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stamp = room.since
        room.wake = self.wake

    def wake(self) -> None:
        """Look again soon. Callable from any thread."""
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wake.set)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            await self._keep()
        finally:
            await self.answers.close()

    async def _keep(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.advance()
            except Exception as exc:
                log.warning("Team chat check failed (%s). It will try again.", type(exc).__name__)
            try:
                await asyncio.wait_for(self._wake.wait(), POLL_SECONDS)
            except TimeoutError:
                pass

    def _look(self) -> None:
        stamp = utc_stamp(datetime.now(timezone.utc) - timedelta(seconds=OVERLAP_SECONDS))
        for conversation_id in self.room.changed_since(self._stamp):
            try:
                self.room.look(conversation_id)
            except Exception as exc:  # One agent that cannot be read must not hide the others.
                log.warning("Could not read how an agent stands (%s)", type(exc).__name__)
        self._stamp = stamp
        self.room.reply()

    async def advance(self) -> None:
        await asyncio.to_thread(self._look)
        paused = await asyncio.to_thread(lambda: self.room.paused)
        for conversation_id, items in (await asyncio.to_thread(self.room.due)).items():
            busy = await asyncio.to_thread(self.room.busy, conversation_id)
            owner = [item for item in items if item["sender_name"] == OWNER]
            if owner and not busy and await asyncio.to_thread(self.room.claim, owner):
                self._pass_on(conversation_id, owner)
                continue  # It works now, and reads what others wrote while it does.
            agent = await asyncio.to_thread(self.room.agent, conversation_id)
            if paused or owner or busy and not (agent and agent["kind"] == "lead"):
                continue
            by_sender: dict[str | None, list[dict[str, Any]]] = {}
            for item in items:
                by_sender.setdefault(item["sender"], []).append(item)
            for found in by_sender.values():
                if not self.answers.full and await asyncio.to_thread(self.room.claim, found, self.answers.seconds):
                    self.answers.start(conversation_id, found)

    def _pass_on(self, conversation_id: str, items: list[dict[str, Any]]) -> None:
        try:
            self.room.hand_over(conversation_id, items)
        except RunBusyError:  # It began to work just now and reads them there.
            self.room.hold(items, 0)
        except Exception as exc:
            self.room.refuse(conversation_id, items, _safe_error(exc))


def install(app, room: TeamChat, guard, body, valid_id) -> None:
    """HTTP entry points for the page."""

    @app.get("/api/team-chat")
    def show(request: Request, before: int | None = None):
        found = room.messages(before=before)
        return json_reply({**room.describe(), "messages": found, "more": len(found) == PAGE}, request)

    @app.put("/api/team-chat")
    async def change(request: Request):
        guard(request)
        data = await body(request)
        if data.keys() != {"paused"} or not isinstance(data["paused"], bool):
            raise HTTPException(422, "paused must be true or false")
        await asyncio.to_thread(room.pause, data["paused"])
        return {"paused": data["paused"]}

    @app.post("/api/team-chat/messages")
    async def write(request: Request):
        guard(request)
        data = await body(request)
        if data.keys() - {"text", "to"}:
            raise HTTPException(422, "Unknown message field")
        to = valid_id(data["to"]) if data.get("to") is not None else None
        try:
            return {"message": await asyncio.to_thread(room.write, data.get("text", ""), to)}
        except NobodyWorksError as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
