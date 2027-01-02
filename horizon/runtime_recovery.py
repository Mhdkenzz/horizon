"""Keep a run going through failures: retries, budgets that grow with progress, and automatic resume.

Every limit here is finite. A request is repeated a few times, a budget grows a few times and only while the run
gets somewhere, and a stopped run is continued by Horizon itself a few times in a row before a person must look.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from .coding import EDIT_TOOLS
from .common import switched_on
from .ledger import encode
from .providers import ProviderAllowance, ProviderUnavailable
from .run_policy import RunPolicy

if TYPE_CHECKING:
    from .ledger import Ledger

log = logging.getLogger(__name__)

RETRY_WAITS = (2, 8, 30, 60, 120)  # Seconds before each repeat of one failed model request.
CHAT_RETRY_WAITS = (2, 8)  # Someone is waiting for a chat reply, so it says what is wrong sooner.
MAX_RUN_RETRIES = 12  # Repeats in one run, over all its requests.
MIN_RETRY_SECONDS = 20  # What must be left of the run after waiting, or the wait is pointless.

GROWING_BUDGETS = ("tool_calls", "model_turns", "seconds")

SAME_CHECK_FAILURES = 3  # The same failure after this many different edits: suggest another approach.
STUCK_CHECK_FAILURES = 6  # Still the same: the run gets no more budget.
FAILED_CALLS = 4
STUCK_FAILED_CALLS = 12

MAX_AUTO_RESUMES = 3  # In a row, without a person in between.
OUTAGE_DELAYS = (300, 1200, 3600)
ALLOWANCE_DELAY = 3600  # When the reset time is not known.
RESUME_WINDOW = 24 * 3600  # A resume that is later than this, or this overdue, is left to a person.

_NOISE = re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|seconds?)\b|0x[0-9a-fA-F]+|/tmp/\S+|\d\d:\d\d:\d\d(?:\.\d+)?")


def auto_resume_enabled(env=None) -> bool:
    return switched_on("HORIZON_AUTO_RESUME", env=env)


def _new_work(steps, first):
    """Of the tool steps from index ``first`` on: how many there are, how many succeeded with something not done
    before in the run, and how many of those are edits."""
    seen, fresh, edits = set(), 0, 0
    for index, step in enumerate(steps):
        if step["status"] != "succeeded":
            continue
        key = step["name"] + encode(step["input"])
        if index >= first and key not in seen:
            fresh += 1
            edits += step["name"] in EDIT_TOOLS
        seen.add(key)
    return len(steps) - first, fresh, edits


class RunRecovery:
    """What one run has used of its retries and extra budget, and whether it is going in circles."""

    def __init__(self, config, extensions, *, waits=RETRY_WAITS, shared=False):
        self.waits = waits
        self.shared = shared  # Several agents take turns in this run, so their failures are not one pattern.
        self.retries = 0
        self.base = {kind: config["budgets"][kind] for kind in GROWING_BUDGETS}
        # A run that does not say which limits the user chose keeps all of them.
        fixed = config.get("fixed_budgets", GROWING_BUDGETS)
        self.left = {kind: 0 if kind in fixed else extensions for kind in GROWING_BUDGETS}
        self.marks = dict.fromkeys(GROWING_BUDGETS, 0)
        self.growing = asyncio.Lock()  # Helpers share the budgets and may reach a limit at the same time.
        self.timer: asyncio.Timeout | None = None
        self._check_stuck = False
        self._check: tuple[str, int] | None = None  # The last failure of the check, and how often it came back.
        self._edited = False
        self._failed_calls = 0

    @property
    def stuck(self):
        return self._check_stuck or self._failed_calls >= STUCK_FAILED_CALLS

    def progressing(self, steps, kind):
        recent, fresh, edits = _new_work(steps, self.marks[kind])
        return recent > 0 and not self.stuck and (edits > 0 or fresh * 2 >= recent)

    def note(self, name, result):
        """Add advice to a tool result when the run keeps failing in the same way."""
        if self.shared or not isinstance(result, dict):
            return result
        failed = bool(result.get("error") or result.get("timed_out") or result.get("returncode", 0) != 0)
        if name == "run_verification" and "returncode" in result:
            return self._note_check(result, failed)
        if name in EDIT_TOOLS and not failed:
            self._edited = True
        self._failed_calls = self._failed_calls + 1 if failed else 0
        if self._failed_calls and self._failed_calls % FAILED_CALLS == 0:
            return {**result, "advice": (
                f"The last {self._failed_calls} tool calls all failed. Read their errors together, look at the current "
                "state of the files, and do something different. If a tool cannot work here, use another way.")}
        return result

    def _note_check(self, result, failed):
        if not failed:
            self._check, self._check_stuck, self._edited = None, False, False
            self._failed_calls = 0
            return result
        output = str(result.get("stdout") or "") + str(result.get("stderr") or "") + str(result.get("error") or "")
        signature = f"{result.get('returncode')} {_NOISE.sub('#', output)[-1500:]}"
        if self._check is None or self._check[0] != signature:
            self._check, self._check_stuck = (signature, 1), False
        elif self._edited:  # Running it again on the same files says nothing new.
            self._check = (signature, self._check[1] + 1)
        else:
            return result
        self._edited = False
        count = self._check[1]
        self._check_stuck = count >= STUCK_CHECK_FAILURES
        if count < SAME_CHECK_FAILURES:
            return result
        return {**result, "advice": (
            f"The check has failed the same way {count} times, and your edits since the first did not change its output. "
            "Stop adjusting the same place. Name what you have been assuming, test that against the code and the full "
            "output, and look for the cause elsewhere: another file, a caller, the setup, or your reading of the task. "
            "Undo edits that did not help, then try a different approach.")}


class Recovery:
    """Runtime component; shares run state through the lifecycle facade."""

    if TYPE_CHECKING:
        ledger: Ledger
        auto_resume: Any

    def _run_recovery(self, mode, config, provider):
        """Start this run's recovery state, with budgets of its own to grow."""
        config["budgets"] = dict(config["budgets"])
        config["run_budget_caps"] = dict(config.get("run_budget_caps", config["budgets"]))
        # Rooms and groups give each member a small fixed share.
        shared = mode in ("room", "agent_room") or bool(config.get("agent_profiles"))
        coding = mode == "coding"
        extensions = 0 if shared else getattr(getattr(provider, "profile", None), "extensions", 2)
        return RunRecovery(config, extensions, shared=shared,
                           waits=RETRY_WAITS if coding else CHAT_RETRY_WAITS)

    async def _grow(self, run_id, config, kind) -> int:
        """Give a run that is getting somewhere another round of one budget. Returns how much was added."""
        state = config.get("_recovery")
        if state is None or not state.left[kind]:
            return 0
        before = state.left[kind]
        async with state.growing:
            if state.left[kind] < before:
                return state.base[kind]  # Another helper asked first, and what it got is shared.
            return await self._grow_now(run_id, config, kind, state)

    async def _grow_now(self, run_id, config, kind, state) -> int:
        steps = [step for step in await asyncio.to_thread(self.ledger.steps, run_id)
                 if step["kind"] == "tool" and not step["input"].get("harness")]
        if not state.progressing(steps, kind):
            return 0
        if kind == "seconds":
            deadline = config["_deadline"] + state.base[kind]
            try:
                state.timer.reschedule(deadline)
            except (AttributeError, RuntimeError):  # No timer, or it has just run out.
                return 0
            config["_deadline"] = deadline
        state.left[kind] -= 1
        state.marks[kind] = len(steps)
        for budgets in (config["budgets"], config["run_budget_caps"]):
            budgets[kind] += state.base[kind]
        self._event(run_id, "budget_extended", {"budget": kind, "added": state.base[kind],
                                                "limit": config["budgets"][kind], "extensions_left": state.left[kind]})
        return state.base[kind]

    @staticmethod
    def _give_back(config, seconds):
        """Add the time a run spent waiting for another agent to its deadline."""
        state = config.get("_recovery")
        try:
            state.timer.reschedule(config["_deadline"] + seconds)
        except (AttributeError, RuntimeError):  # No timer, or it has just run out.
            return
        config["_deadline"] += seconds

    async def _keep_time(self, run_id, config):
        """Add time before the last half runs out, since one model reply can take minutes."""
        state = config.get("_recovery")
        if state is not None and config["_deadline"] - asyncio.get_running_loop().time() < state.base["seconds"] / 2:
            await self._grow(run_id, config, "seconds")

    async def _edits_made(self, run_id):
        """How many different edits this run has made."""
        steps = await asyncio.to_thread(self.ledger.steps, run_id)
        return _new_work([step for step in steps if step["kind"] == "tool"], 0)[2]

    def _retry_wait(self, config, exc, attempt):
        """Seconds to wait before asking the model again, or None when that is no use."""
        state = config.get("_recovery")
        if (state is None or not isinstance(exc, ProviderUnavailable) or state.retries >= MAX_RUN_RETRIES
                or attempt >= min(exc.retries, len(state.waits))):
            return None
        wait = state.waits[attempt]
        if config["_deadline"] - asyncio.get_running_loop().time() < wait + MIN_RETRY_SECONDS:
            return None
        state.retries += 1
        return wait

    def _auto_resumes(self, run_id):
        """How many times in a row Horizon itself continued the work that led to this run."""
        count = 0
        for origin in reversed(self.ledger.lineage(run_id)):
            if not self.store.events(origin, kind="auto_resumed"):
                break
            count += 1
        return count

    async def _later(self, run_id, config, provider, exc) -> tuple[float, str] | None:
        """When to continue a run that an outage or a usage limit stopped, and what to tell the user."""
        if self.auto_resume is None or config.get("goal_id") or not isinstance(
                exc, (ProviderUnavailable, ProviderAllowance)):
            return None
        try:
            # Nothing was done yet, so nothing is lost by asking again. Nobody would ask again for a scheduled message, or
            # for a lead chat or its thread that Horizon itself gave this turn.
            if not config.get("automatic") and not config.get("scheduled") and not any(
                    step["status"] == "succeeded" for step in self.ledger.steps(run_id)):
                return None
            attempt = self._auto_resumes(run_id)
            if attempt >= MAX_AUTO_RESUMES:
                return None
            delay: float = OUTAGE_DELAYS[attempt]
            if isinstance(exc, ProviderAllowance):
                resets_at = await self._allowance_reset(provider)
                delay = max(60, resets_at - time.time() + 60) if resets_at else ALLOWANCE_DELAY
            # A recurring job has its next turn, but a one-time job in a chat has none, so that waits as long as it takes.
            if delay > RESUME_WINDOW and (config.get("scheduled") != "once" or config.get("automatic")):
                return None
        except Exception:
            log.warning("Could not plan an automatic resume", exc_info=True)
            return None
        minutes = max(1, round(delay / 60))
        wait = f"{minutes} minutes" if minutes < 90 else f"{round(minutes / 60)} hours"
        return time.time() + delay, f" Horizon will continue this by itself in about {wait}."

    @staticmethod
    async def _allowance_reset(provider):
        ask = getattr(provider, "allowance_resets_at", None)
        if ask is None:
            return None
        try:
            return await asyncio.wait_for(ask(), 30)
        except Exception:
            return None

    async def resume_due(self):
        """Continue the runs whose time has come. A run that may not resume is left as it is, with the reason."""
        if self.auto_resume is None:
            return
        for item in await asyncio.to_thread(self.ledger.due_resumes):
            run_id = item["run_id"]
            config = (self.ledger.inputs(run_id) or {}).get("config") or {}
            if config.get("goal_id") or config.get("worker_seconds"):
                self.ledger.clear_resume(run_id)
                continue  # The goal, or the lead chat's supervisor, decides what follows its own runs.
            try:
                if item["resume_at"] < time.time() - RESUME_WINDOW:
                    raise ValueError("It was stopped, or Horizon was off when it should have gone on")
                if self._auto_resumes(run_id) >= MAX_AUTO_RESUMES:
                    raise ValueError(f"Horizon already continued this {MAX_AUTO_RESUMES} times in a row")
                self.auto_resume(run_id)
            except Exception as exc:
                if not self.ledger.clear_resume(run_id):
                    continue  # Stopped or continued since the list was read; whoever did that reports it.
                self._event(run_id, "auto_resume_skipped", {"reason": str(exc)[:300]})
                run = self.store.get_run(run_id)
                if run and self.store.latest_run(run["conversation_id"])["id"] == run_id:
                    self._report_back(run_id, run["status"], run["error"])

    def _continuation_note(self, run_id):
        """What a run that continues stopped work should know about how that work stopped."""
        inputs = self.ledger.inputs(run_id) or {}
        parent = self.store.get_run(inputs["parent_id"]) if inputs.get("parent_id") else None
        before = self.ledger.inputs(inputs["parent_id"]) if parent else None
        if not parent or not before or parent["status"] == "completed" or before["goal"] != inputs["goal"]:
            return ""
        coding = RunPolicy.for_run(parent["mode"], inputs.get("task_id"), inputs["config"]).verification
        return ("An earlier run of this same request stopped before it was done. Reason (data): "
                + encode(str(parent.get("error") or parent["status"])[:300])
                + ". Continue from the current state" + (" of the files" if coding else "")
                + " and the receipts; do not start over. If the earlier approach kept failing, use a different one. "
                "Whoever reads your final answer sees only that one, so it must cover the whole request, also what the "
                "earlier run already did.")
