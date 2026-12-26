"""Start code work from a chat: a coding run in the repository's own worktree that reports back when it ends."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
from pathlib import Path
from typing import Any

from .coding import schema
from .memory import UNTRUSTED_TOOLS
from .runtime_support import _safe_error, _sanitize_text

START_CODING = "start_coding_task"
MAX_TASKS_PER_RUN = 2
MAX_TASK_CHARS = 8_000
MAX_REPORT_CHARS = 2_000
MAX_REPOSITORIES = 30


class CodeHandoff:
    """Runtime component; shares run state through the lifecycle facade."""

    def _repository_names(self) -> dict[str, dict[str, Any]]:
        """Registered repositories that exist, by folder name, or by full path where two share a name."""
        if self.workspaces is None:
            return {}
        found = [item for item in self.workspaces.repositories() if Path(item["path"]).is_dir()][:MAX_REPOSITORIES]
        names = [Path(item["path"]).name for item in found]
        return {name if names.count(name) == 1 else item["path"]: item for name, item in zip(names, found)}


    def _handoff_schema(self, run_id, writable, config):
        """The tool for a plain, writable owner chat. A run with an agent profile or its own tool list never gets it,
        because the coding run would have more tools than its owner gave the chat. Nor does a goal's step or a
        thread: whoever started them reads their report when they end, and this work ends later."""
        run = self.store.get_run(run_id) or {}
        if (not writable or config.get("allow_writes", True) is not True or run.get("mode") != "chat"
                or (self.ledger.inputs(run_id) or {}).get("task_id")
                or any(config.get(key) for key in ("agent_profile", "agent_profiles", "bound_agent", "tools_allow",
                                                    "goal_id", "thread_id"))):
            return None
        names = self._repository_names()
        if not names:
            return None
        return schema(START_CODING, "Start code work in one of the user's Git repositories. Use it when the user asks to "
                      "change, fix or add code there. The work runs by itself in a separate copy of the last commit, "
                      "runs the tests, and reports back in this chat. Nothing reaches the repository until the user "
                      "accepts it, so it needs no permission. Never use it for files in this chat's workspace.",
                      {"repository": {"type": "string", "enum": sorted(names)},
                       "task": {"type": "string", "description": "Everything the user asked for and every constraint. "
                                "The coding run cannot see this chat."}}, ["repository", "task"])


    async def _start_coding_task(self, run_id, args) -> dict[str, Any]:
        task_text = args["task"].strip()
        if not 1 <= len(task_text) <= MAX_TASK_CHARS:
            return {"error": f"task must have 1 to {MAX_TASK_CHARS} characters"}
        repository = (await asyncio.to_thread(self._repository_names)).get(args["repository"])
        if repository is None:
            return {"error": "Unknown repository"}
        started = sum(step["name"] == START_CODING and step["status"] == "succeeded" for step in self.ledger.steps(run_id))
        if started >= MAX_TASKS_PER_RUN:
            return {"error": f"This reply already started {MAX_TASKS_PER_RUN} coding tasks. Tell the user what is left"}
        run, inputs = self.store.get_run(run_id), self.ledger.inputs(run_id)
        origin = run["conversation_id"]
        config: dict[str, Any] = {"origin_conversation": origin, "origin_repository": args["repository"]}
        if inputs["config"].get("skills_deny"):
            config["skills_deny"] = inputs["config"]["skills_deny"]
        # A web page may have shaped this task, and web tools could then carry the repository's code out.
        if (inputs["config"].get("allow_web", True) is not True
                or self.store.conversation_used_tools(origin, UNTRUSTED_TOOLS)):
            config["allow_web"] = False
        workspace = None
        try:
            creating = asyncio.create_task(asyncio.to_thread(self.workspaces.create, repository["id"]))
            try:
                workspace = await asyncio.shield(creating)
            except asyncio.CancelledError:  # The thread goes on regardless, and nobody would use its worktree.
                async def clean_up():
                    with contextlib.suppress(Exception):
                        unused = await creating
                        await asyncio.to_thread(self.workspaces.decide, unused["id"], "discarded")
                cleaning = asyncio.create_task(clean_up())
                while not cleaning.done():  # However often it is stopped meanwhile.
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait({cleaning})
                raise
            conversation = self.store.create_conversation(
                title=_sanitize_text(task_text.splitlines()[0])[:80], mode="coding")["id"]
            coding = self.start(conversation, task_text, model=run["model"], mode="coding",
                                provider_id=inputs["provider"], config=config, task_id=workspace["id"])
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if workspace is not None:
                await asyncio.to_thread(self.workspaces.decide, workspace["id"], "discarded")
            return {"error": f"The coding task could not start: {_safe_error(exc)}"}
        self._event(run_id, "coding_task_started", {"run_id": coding["id"], "conversation_id": conversation,
                                                    "task_id": workspace["id"], "repository": args["repository"]})
        return {"started": True, "run_id": coding["id"], "conversation_id": conversation, "task_id": workspace["id"],
                "note": "It is working now and will report in this chat when it ends. Tell the user that it started, "
                        "and do not say that the work is done."}


    def _report_back(self, run_id, status, error=None):
        """Post the end of a coding run to the chat that started it. Never changes how the run ended."""
        try:
            if report := self._report_for(run_id):
                report(status, error)
        except Exception as exc:
            self._event(run_id, "report_failed", {"error": _safe_error(exc)})


    def _report_for(self, run_id):
        """What posts the end of a coding run to the chat that started it, or None when no chat did. Everything it
        needs is read here, so that it can write within the step that ends the run."""
        try:
            inputs = self.ledger.inputs(run_id) or {}
            config = inputs.get("config") or {}
            origin = config.get("origin_conversation")
            if not origin:
                return None
            name = config.get("origin_repository") or "the repository"
            replies = [event["data"].get("content") for event in self.store.events(run_id, kind="message")
                       if event["data"].get("role") == "assistant" and not event["data"].get("tool_calls")]
            last = str(replies[-1] or "").strip()[:MAX_REPORT_CHARS] if replies else ""
            task_id = inputs["task_id"]
        except Exception as exc:
            self._event(run_id, "report_failed", {"error": _safe_error(exc)})
            return None

        def post(status, error=None, connection=None):
            answer = last
            if status == "completed":
                text = (f"The code work in {name} is done and its checks passed.\n\n{answer}\n\nIt is waiting for you to "
                        f"accept it. See the changes with `horizon code review {task_id}`.")
            elif status == "cancelled":
                text = f"The code work in {name} was stopped. Nothing reached the repository."
            else:
                if not answer.startswith("This run is not"):  # That reply gives the reason itself.
                    answer = f"{(error or status).rstrip('.')}." + (f"\n\n{answer}" if answer else "")
                text = (f"The code work in {name} is not finished, and nothing reached the repository.\n\n{answer}\n\n"
                        f"See what it changed so far with `horizon code review {task_id}`.")
            self.store.add_message(origin, "assistant", _sanitize_text(text), connection=connection)
        return post
