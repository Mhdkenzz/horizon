"""Subagents for a Horizon thread: a few read-only helpers that look into parts of its task side by side."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from .coding import schema
from .run_policy import RunPolicy
from .runtime_prompt import developer_context
from .runtime_support import _safe_error, _sanitize_text

if TYPE_CHECKING:
    from .ledger import Ledger
    from .store import Store

HELPERS = "ask_helpers"
MAX_HELPERS = 3
MAX_ROUNDS = 2
HELPER_CALLS = 10
HELPER_SECONDS = 240
HELPER_REPORT = 2_500
PROMPT = ("You are a helper of another assistant. Look into the question below with the file tools, which only read, and answer it "
          "in a few sentences with file names and line numbers. Say what you could not find out. You cannot ask anything back.")


class Helpers:
    """Runtime component; shares run state through the lifecycle facade."""

    if TYPE_CHECKING:
        store: Store
        ledger: Ledger
        _agent_loop: Any
        _event: Any

    def _helper_schema(self, config, writable) -> dict[str, Any] | None:
        if not writable or config.get("subagents") is not True:
            return None
        return schema(HELPERS, "Have up to 3 helpers read files and answer one question each, side by side. They cannot see this "
                      "task and cannot change anything, so put everything they need in the question.",
                      {"questions": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_HELPERS}},
                      ["questions"])

    async def _ask_helpers(self, run_id, conversation_id, args, toolbox, provider, config) -> dict[str, Any]:
        """The helpers' answers. Their model turns and tool calls count against this run's own budgets."""
        questions = [item.strip() for item in args["questions"] if item.strip()][:MAX_HELPERS]
        if not questions:
            return {"error": "Give at least one question"}
        rounds = sum(step["name"] == HELPERS and step["status"] == "succeeded" for step in self.ledger.steps(run_id))
        if rounds >= MAX_ROUNDS:
            return {"error": f"The helpers were already asked {MAX_ROUNDS} times in this run. Go on yourself"}
        # Only the main worker answers for the checklist, so a helper has none.
        reads = ["list_files", "read_file", "read_artifact"]
        allowed = config.get("tools_allow", reads)
        settings = {**config, "_policy": RunPolicy.CONVERSATION, "allow_writes": False, "allow_web": False, "subagents": False,
                    "tools_allow": [name for name in reads if name in allowed]}

        async def ask(number, question):
            name = f"helper {rounds * MAX_HELPERS + number}"
            self._event(run_id, "agent_started", {"agent": name, "task": _sanitize_text(question)[:300]})
            messages = [developer_context([("Helper", PROMPT)]), {"role": "user", "content": question}]
            messages.insert(0, {"role": "system", "content": "You are Horizon, a helpful assistant."})
            try:
                async with asyncio.timeout(HELPER_SECONDS):
                    answer = await self._agent_loop(run_id, conversation_id, provider, messages, agent=name, writable=False,
                                                    max_calls=HELPER_CALLS, config=settings, toolbox=toolbox)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # One helper's failure leaves the others' answers.
                answer = "No answer: " + ("it took too long" if isinstance(exc, TimeoutError) else _safe_error(exc))
            self._event(run_id, "agent_completed", {"agent": name})
            return {"question": question[:200], "answer": answer[:HELPER_REPORT]}

        return {"answers": list(await asyncio.gather(*(ask(number, question) for number, question in enumerate(questions, 1))))}
