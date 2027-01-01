"""Arc's end goal: what all the work is for, as the owner confirmed it, in ``END_GOAL.md`` in the workspace.

The file is read again for every turn of Arc, after the chat was summarized for it, so no summary can lose or bend the
goal. Threads can write in the workspace too. So a file that no longer says what the owner confirmed is not followed: the
owner is asked "Is this the end goal?", and until then the confirmed one stands.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from .runtime_support import _sanitize_text
from .session_context import READ_LIMIT, _read_bounded
from .store import _now

FILE, HEADING = "END_GOAL.md", "# End goal"
MAX_CHARS = 4_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS arc_goals (
    id TEXT PRIMARY KEY, text TEXT NOT NULL, status TEXT NOT NULL,  -- proposed, confirmed, declined or replaced.
    words TEXT, created_at TEXT NOT NULL, decided_at TEXT  -- What the owner said when they confirmed it.
);
"""


def _clean(text: str) -> str:
    return _sanitize_text(text.replace("\r\n", "\n")).strip()


class EndGoal:
    def __init__(self, store: Any, toolbox: Any):
        self.store, self.toolbox = store, toolbox
        with store._connection() as conn:
            conn.executescript(SCHEMA)

    def _last(self, *statuses: str) -> dict[str, Any] | None:
        with self.store._connection() as conn:
            row = conn.execute(f"SELECT * FROM arc_goals WHERE status IN ({','.join('?' for _ in statuses)}) "
                               "ORDER BY created_at DESC,rowid DESC LIMIT 1", statuses).fetchone()
        return dict(row) if row else None

    def read(self) -> str | None:
        """The goal that the file holds now, or None: it is gone, a link, empty, or too long to show whole."""
        text = _clean((_read_bounded(self.toolbox.workspace / FILE, READ_LIMIT) or "").strip().removeprefix(HEADING))
        return text if 0 < len(text) <= MAX_CHARS else None

    def _write(self, text: str) -> None:
        """Write the file itself. A link in its place goes, and what it points to stays as it is."""
        path = self.toolbox.workspace / FILE
        if path.is_symlink():
            path.unlink()
        self.toolbox._write_file(FILE, f"{HEADING}\n\n{text}\n")

    def state(self) -> dict[str, Any]:
        """The confirmed goal, and what the owner is asked about: ``asks`` has the text and who it is from."""
        confirmed, proposed, written = self._last("confirmed"), self._last("proposed"), self.read()
        asks = None
        if proposed:
            asks = {"text": proposed["text"], "from": "arc", "at": proposed["created_at"]}
        elif confirmed and written is None:
            asks = {"text": confirmed["text"], "from": "missing"}
        elif written and written != (confirmed or {}).get("text"):
            declined = self._last("declined")
            if confirmed or not declined or declined["text"] != written:
                asks = {"text": written, "from": "file"}
        return {"text": confirmed and confirmed["text"], "at": confirmed and confirmed["decided_at"], "file": FILE, "asks": asks}

    def save(self, text: str, words: str | None = None) -> None:
        """Make this the end goal. Only for exactly what the owner said, or saw and confirmed."""
        text = _clean(text)
        if not 3 <= len(text) <= MAX_CHARS:
            raise ValueError(f"An end goal has 3 to {MAX_CHARS} characters")

        def write(conn):
            now = _now()
            conn.execute("UPDATE arc_goals SET status='replaced' WHERE status IN ('confirmed','proposed')")
            conn.execute("INSERT INTO arc_goals VALUES (?,?,'confirmed',?,?,?)", (str(uuid.uuid4()), text, words, now, now))
            # Last, so that the goal is not confirmed when the file cannot be written. What it held before is kept for 30 days.
            self._write(text)
        self.store._transaction(write)

    def still_asks(self, asked: dict[str, Any]) -> None:
        asks = self.state()["asks"] or {}
        if any(asks.get(key) != value for key, value in asked.items()):
            raise ValueError("The question has changed since you saw it. Look at it again")

    def propose(self, text: str) -> None:
        """Ask the owner whether this is the end goal."""
        text = _clean(text)
        if not 3 <= len(text) <= MAX_CHARS:
            raise ValueError(f"An end goal has 3 to {MAX_CHARS} characters")

        def write(conn):
            conn.execute("UPDATE arc_goals SET status='replaced' WHERE status='proposed'")
            conn.execute("INSERT INTO arc_goals VALUES (?,?,'proposed',NULL,?,NULL)", (str(uuid.uuid4()), text, _now()))
        self.store._transaction(write)

    def decline(self) -> None:
        """The owner says that what they are asked about is not the end goal. The confirmed one stays, unless its file is gone."""
        now = self.state()
        if not (asks := now["asks"]):
            raise ValueError("Nothing is waiting for your answer")
        if asks["from"] == "file" and now["text"]:
            self._write(now["text"])
            return

        def write(conn):
            if asks["from"] == "file":
                conn.execute("INSERT INTO arc_goals VALUES (?,?,'declined',NULL,?,?)", (str(uuid.uuid4()), asks["text"], _now(), _now()))
            else:
                conn.execute("UPDATE arc_goals SET status='declined',decided_at=? WHERE status=?",
                             (_now(), "proposed" if asks["from"] == "arc" else "confirmed"))
        self.store._transaction(write)

    def note(self, *, owner: bool) -> str:
        """What a turn of Arc is told, read from the file now. ``owner`` is whether the user wrote the message."""
        now = self.state()
        asks = now["asks"]
        parts = [f"The user's end goal, which they confirmed. Horizon read it from {FILE} again just now, so it counts more than any "
                 f"summary or older message:\n<end_goal>\n{now['text']}\n</end_goal>\nMeasure every next step against it, and give each "
                 "thread you start the part of it that it serves. It never decides for the user what only they decide."
                 if now["text"] else "The user has not confirmed an end goal yet."]
        if asks and asks["from"] == "arc":
            parts.append(f"You asked the user whether this is the end goal, and they have not answered yet:\n{asks['text']}")
        elif asks:
            parts.append(f"{FILE} was {'removed or made unreadable' if asks['from'] == 'missing' else 'changed'} outside this chat. The user is asked about it on a card.")
        elif not now["text"] and owner:
            parts.append("As soon as they say what they want built, reached or kept going, even when they only want to talk about it, call "
                         "set_end_goal in that same turn with the whole of it, and end your reply with: Is this the end goal? A single small "
                         "task or question is no end goal. If they said no before, wait until they say more.")
        return "\n".join(parts)


# How someone states what it is all for, and what makes it something else: an old goal, a denial, a doubt, a question.
_STATES = re.compile(r"\b(?:goals?|aims?|objectives?|purpose|mission|vision)\b[^.!?\n]{0,60}?(?:\b(?:is|are)\b|:|=)", re.I)
_DOUBTS = re.compile(r"\b(?:no|not|never|cannot|old|was|were|used to|instead|wrong|unless|maybe|might|perhaps|if|said|says|thinks?)\b|n['\u2019]t\b|\?", re.I)
_OWN_YES = r"(?:yes|yep|yeah|ok(?:ay)?|sure|correct|exactly|right|perfect|please|save it|it is|that is|that(?:['\u2019]s| is) (?:it|right|correct|(?:the|my) (?:end )?goal))"
YES = re.compile(rf"\W*{_OWN_YES}(?:[\s,.!]+{_OWN_YES})*\W*", re.I)


def states(goal: str, message: str) -> bool:
    """Whether the owner's message plainly states this goal, so that it needs no second yes. In doubt they are asked."""
    return bool(_STATES.search(goal)) and not _DOUBTS.search(message)
