"""Lifecycle facade for Horizon runs."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

from .builtin import BUILTIN_SKILL_IDS
from .codex import RUN_ID, THREAD_SCOPE
from .handoff import CodeHandoff
from .helpers import Helpers
from .errors import RunBusyError as RunBusyError
from .coding import CodingTools, worktree_digest
from .ledger import Ledger, RunInactive, StopRequested, budgets_for
from .learning import improve_draft, propose_skill
from .memory import auto_memory_enabled, post_task_check_enabled
from .profiles import KNOWN_TOOLS
from .providers import Provider, ProviderLimit, ProviderRegistry, prepare_provider
from .run_policy import RunPolicy
from .runtime_after import AfterRun
from .runtime_compression import MAX_CONTEXT_CHARS as MAX_CONTEXT_CHARS, _bound_protocol_messages as _bound_protocol_messages
from .runtime_loop import AGENT_ROLES as AGENT_ROLES, MAX_ASSISTANT_CHARS as MAX_ASSISTANT_CHARS
from .runtime_loop import ConversationLoop, IncompleteRun
from .runtime_prompt import PromptAssembly
from .runtime_recovery import GROWING_BUDGETS, Recovery
from .runtime_support import _safe_episode_text, _safe_error, _sanitize_json_value as _sanitize_json_value, _sanitize_text
from .runtime_tools import ToolDispatch, _normalize_allow_web, _normalize_allow_writes, _tool_schemas as _tool_schemas, _truncate_result as _truncate_result
from .runtime_verification import TaskVerification
from .session_context import past_chat_scope
from .store import Store
from .tools import Toolbox
from .workers import LABELS as WORKER_LABELS, ExternalWorker, WorkerRuns


CANCEL_SECONDS = 10  # How long another thread waits for the event loop to take a cancellation.


class Runtime(ConversationLoop, PromptAssembly, ToolDispatch, TaskVerification, Recovery, AfterRun, CodeHandoff, Helpers,
              WorkerRuns):
    """Lifecycle facade for background turns, leases, persistence and recovery."""

    def __init__(self, store: Store, toolbox: Any, provider: Provider | ProviderRegistry, *, workspaces=None,
                 auto_memory: bool | None = None, post_task_check: bool | None = None):
        # Automatic SQLite memory (extract after chats, recall by search) and the post-task check default to
        # HORIZON_AUTO_MEMORY / HORIZON_POST_TASK_CHECK; MEMORY.md and USER.md are owner-edited only.
        self.store = store
        self.auto_memory = auto_memory_enabled() if auto_memory is None else bool(auto_memory)
        self.post_task_check = post_task_check_enabled() if post_task_check is None else bool(post_task_check)
        self._after_run_tasks: set[asyncio.Task] = set()
        self._after_run_slots: asyncio.Semaphore | None = None
        self._run_recall: dict[str, str] = {}
        self.toolbox = toolbox
        if store.owner_root and isinstance(toolbox, Toolbox):
            toolbox.protect(store.owner_root / "SOUL.md")
        self.provider = provider
        self.ledger = Ledger(store)
        self.workspaces = workspaces
        self._turns: dict[str, int] = {}
        self._tool_uses: dict[str, int] = {}
        self._member_turns: dict[tuple[str, str], int] = {}
        self._member_tool_uses: dict[tuple[str, str], int] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self._active_conversations: dict[str, str] = {}
        self._cancelled: set[str] = set()
        self._undone_edits: dict[tuple[str, str], int] = {}  # The turn in which a resumed run was told an edit may be undone.
        self._terminal_runs: set[str] = set()
        self._run_skills: dict[str, list[dict[str, str]]] = {}
        self._run_commitments: dict[str, list[dict[str, Any]]] = {}
        self._session_documents: dict[str, dict[str, str]] = {}
        self._past_chat_search_authorized: dict[str, tuple[str, str, int]] = {}
        self.auto_resume = None  # Set by a server that continues stopped runs: resumes a run id, returns the new run.
        self._outcome_lock = threading.RLock()
        self.owner = f"worker-{uuid4().hex}"
        self._heartbeat: asyncio.Task | None = None
        self._chars_per_token: dict[str, float] = {}
        self.goals: Any = None  # Saved goals, when the server drives them (goals.py).
        self.leads: Any = None  # Lead chats and their threads, when the server runs them (leads.py).
        self.room: Any = None  # The team chat, when the server keeps one (teamchat.py).


    def start(self, conversation_id: str, content: str, model: str | None = None,
              mode: str = "chat", provider_id: str | None = None, *,
              config=None, task_id=None, parent_id=None, request_id=None,
              request_fingerprint=None, expected_run_id=None, past_chat_search=None,
              owner_authorized=False, planned=False, within=None) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string")
        if task_id and self.workspaces is not None:
            self.workspaces.require_owned(task_id)
        active = self._active_conversations.get(conversation_id)
        if not request_id and active and self._is_running(active):
            raise RunBusyError("A run is already active for this conversation")
        selected = self._resolve_provider(provider_id, model)
        config = dict(config or {})
        if isinstance(selected, ExternalWorker) and (self.leads is None or "worker_seconds" not in config):
            raise ValueError(f"{selected.label} works only in the threads of a lead chat")
        if "allow_web" in config:  # runtime entry: only an explicit True enables web (0, "false", ... are off)
            config["allow_web"] = _normalize_allow_web(config["allow_web"])
        if "allow_writes" in config:  # runtime entry: only an explicit True enables writes (0, "false", ... are off)
            config["allow_writes"] = _normalize_allow_writes(config["allow_writes"])
        if config.get("agent_profiles") and RunPolicy.for_run(mode, task_id, config).verification:
            # Group members get read-only tools without run_verification or check_criterion, so a coding gate
            # could never pass. Refused before the run is saved, so resume is refused the same way.
            raise ValueError("Saved agent groups cannot run coding verification; start a separate coding conversation")
        grant = None
        if past_chat_search is not None:
            scope = past_chat_scope(past_chat_search)
            if scope == "user" and (owner_authorized is not True or mode != "chat"
                    or config.get("agent_profiles") or config.get("agent_profile") or config.get("bound_agent")
                    or not self.store.allows_owner_history(conversation_id)):
                raise ValueError("Owner-wide past-chat search requires an owner-authorized personal chat")
            grant = (conversation_id, scope, self.store.past_chat_boundary())
        for key, cap in (("tools_allow", len(KNOWN_TOOLS)), ("skills_deny", 200)):
            if key not in config:
                continue
            entries = config[key]
            if (not isinstance(entries, (list, tuple)) or len(entries) > cap
                    or any(not isinstance(item, str) or not item.strip() or len(item) > 100 for item in entries)
                    or (key == "tools_allow" and not KNOWN_TOOLS.issuperset(entries))):
                raise ValueError(f"Invalid {key}")
            config[key] = list(dict.fromkeys(entries))
        if "memory_overrides" in config:
            overrides = config["memory_overrides"]
            if (not isinstance(overrides, list) or len(overrides) > 50 or
                    any(not isinstance(key, str) or not key.strip() or len(key) > 200 for key in overrides)):
                raise ValueError("memory_overrides must be a list of memory keys")
            config["memory_overrides"] = list(dict.fromkeys(key.strip() for key in overrides))
        budget_overrides = config.get("budgets", {})
        if not isinstance(budget_overrides, dict):
            raise ValueError("Unknown execution budget")
        # A limit the user chose is kept. A resumed run carries every value, so it also carries which were chosen.
        config.setdefault("fixed_budgets", sorted(budget_overrides.keys() & set(GROWING_BUDGETS)))
        # The model's profile sets defaults; budgets the user gave win.
        profile = getattr(selected, "profile", None)
        defaults = profile.budgets_for(mode) if profile is not None else {}
        if "context_chars" in budget_overrides and "context_tokens" not in budget_overrides:
            # A character cap the user set would lose to the profile's token window, which is checked first.
            defaults.pop("context_tokens", None)
        config["budgets"] = budgets_for(mode, {**defaults, **budget_overrides})
        if config.get("agent_profiles") and "tool_calls" not in budget_overrides:
            config["budgets"]["tool_calls"] = max(config["budgets"]["tool_calls"], len(config["agent_profiles"]))
        if config.get("agent_profiles") and "model_turns" not in budget_overrides:
            config["budgets"]["model_turns"] = max(config["budgets"]["model_turns"],
                                                     len(config["agent_profiles"]) + 1)
        config["run_budget_caps"] = dict(config["budgets"])
        run, created = self.ledger.start(
            conversation_id, selected.provider_id, selected.model, mode, content, config,
            parent_id=parent_id, task_id=task_id, request_id=request_id,
            request_fingerprint=request_fingerprint, expected_run_id=expected_run_id,
            return_created=True, owner=self.owner, planned=planned, within=within)
        if not created:
            return run
        run_id = run["id"]
        if grant:
            self._past_chat_search_authorized[run_id] = grant
        self._active_conversations[conversation_id] = run_id
        task = asyncio.create_task(
            self._run_external(run_id, conversation_id, content, selected, config, task_id) if isinstance(selected, ExternalWorker)
            else self._run(run_id, conversation_id, content, mode, selected, config, task_id))
        self.tasks[run_id] = task
        if self._heartbeat is None or self._heartbeat.done():
            self._heartbeat = asyncio.create_task(self._renew_leases())
        task.add_done_callback(lambda done, rid=run_id, cid=conversation_id: self._task_done(rid, cid, done))
        return run


    def _require_task_owned(self, task_id):
        if self.workspaces is None:
            raise ValueError("Managed coding workspaces are unavailable")
        return self.workspaces.require_owned(task_id)

    def _private_roots(self):
        path = getattr(self.store, "path", None)
        return (Path(path).resolve().parent,) if path and path != ":memory:" else ()


    async def _renew_leases(self):
        """Keep this worker's run leases current while it has active runs. A run this worker no longer
        holds (another worker recovered it) or whose cancellation was requested elsewhere is cancelled."""
        from .ledger import LEASE_SECONDS
        while any(not task.done() for task in self.tasks.values()):
            try:
                # Only runs that existed before renewal looked can be judged by it; one started meanwhile
                # holds a fresh lease that the snapshot simply did not see.
                active = {run_id for run_id, task in self.tasks.items() if not task.done()}
                held, cancel = await asyncio.to_thread(self.ledger.renew, self.owner, run_ids=sorted(active))
                for run_id in active:
                    task = self.tasks.get(run_id)
                    if task is not None and not task.done() and (run_id not in held or run_id in cancel):
                        self.cancel(run_id, requested=run_id in cancel)
            except Exception:  # A missed renewal is retried; the lease has slack for it.
                pass
            await asyncio.sleep(LEASE_SECONDS / 3)


    async def watch_leases(self):
        """Interrupt runs whose leases expire while this worker is serving: other workers' runs, and this
        worker's own runs whose task ended without recording a result. Then continue what is due to resume."""
        from .ledger import LEASE_SECONDS
        while True:
            try:
                await self.resume_due()
            except Exception:
                pass
            await asyncio.sleep(LEASE_SECONDS)
            try:
                active = {run_id for run_id, task in self.tasks.items() if not task.done()}
                await asyncio.to_thread(self.ledger.recover, exclude_runs=active)
            except Exception:
                pass


    async def close(self):
        if self._after_run_tasks:
            try:
                await asyncio.wait_for(self.wait_background(), 10)
            except TimeoutError:
                for pending in list(self._after_run_tasks):
                    pending.cancel()
                await asyncio.gather(*list(self._after_run_tasks), return_exceptions=True)
        if self._heartbeat is not None and not self._heartbeat.done():
            self._heartbeat.cancel()
            await asyncio.gather(self._heartbeat, return_exceptions=True)


    def resume(self, run_id, *, read_only=False, web_off=False, member_profiles=None,
               past_chat_search=None, owner_authorized=False, planned=False):
        ledger = self.ledger
        run, inputs = self.store.get_run(run_id), ledger.inputs(run_id)
        if not run or not inputs or run["status"] not in {"interrupted", "incomplete", "failed", "cancelled"}:
            raise ValueError("Only a stopped run with saved inputs can resume")
        latest = self.store.latest_run(run["conversation_id"])
        if latest is None:
            raise ValueError("Resume from the thread's latest run")
        if latest["id"] != run_id:
            task_id = inputs.get("task_id")
            latest_inputs = ledger.inputs(latest["id"]) or {}
            if (not task_id or latest_inputs.get("task_id") == task_id or
                    ledger.latest_task_run(task_id) != run_id):
                raise ValueError("Resume from the thread's latest run")
        uncertain = ledger.uncertain_steps(run_id)
        if uncertain:
            names = ", ".join(f"{item['name']} ({item['step_id']})" for item in uncertain[:5])
            raise ValueError("A previous action has an unknown outcome; inspect the workspace and resolve "
                             f"each step as applied or not applied before resuming: {names}")
        config = dict(inputs["config"])
        if read_only:
            config["allow_writes"] = False
        if web_off:
            config["allow_web"] = False
        if config.get("agent_profiles"):
            current = member_profiles or {}
            members = []
            for member in config["agent_profiles"]:
                live = current.get(member["name"])
                if live is None:
                    raise ValueError(f"Agent profile {member['name']} no longer exists; start a new run instead")
                saved = member.get("config") or {}
                merged = {**saved, "allow_writes": saved.get("allow_writes", True) is True and live.get("allow_writes", True) is True}
                web = [v for v in (saved.get("allow_web"), live.get("allow_web")) if v is not None]
                if web:  # Saved and live values are both strict: only exactly True keeps web on.
                    merged["allow_web"] = all(v is True for v in web)
                members.append({**member, "config": merged})
            config["agent_profiles"] = members
        return self.start(run["conversation_id"], inputs["goal"], model=run["model"], mode=run["mode"],
                          provider_id=inputs["provider"], config=config, task_id=inputs["task_id"],
                          parent_id=run_id, past_chat_search=past_chat_search, owner_authorized=owner_authorized,
                          planned=planned, within=self.leads.taken_up(run_id) if self.leads else None)


    def cancel(self, run_id: str, *, requested: bool = True) -> bool:
        """Stop a run. ``requested`` is false when nobody asked for it, only this worker no longer holds the run."""
        task = self.tasks.get(run_id)
        if task is None or task.done() or run_id in self._cancelled:
            return False
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if here is not (home := task.get_loop()):  # From a tool's thread. A task may only be cancelled on its own loop.
            async def cancel():
                return self.cancel(run_id, requested=requested)
            return asyncio.run_coroutine_threadsafe(cancel(), home).result(CANCEL_SECONDS)
        self._cancelled.add(run_id)
        try:  # Saved first, so that a crash before the run ends cannot bring it back.
            if requested:  # Otherwise the worker that recovered the run may have planned to go on with it.
                self.ledger.stop(run_id)
        except Exception as exc:
            logging.getLogger(__name__).warning("Could not save a stop (%s)", type(exc).__name__)
        task.cancel()
        return True


    def _resolve_provider(self, provider_id: str | None, model: str | None) -> Any:
        if provider_id in WORKER_LABELS:
            return ExternalWorker(provider_id, model or "default")
        if isinstance(self.provider, ProviderRegistry):
            return self.provider.resolve(provider_id, model)
        if provider_id and provider_id != self.provider.provider_id:
            raise ValueError(f"Runtime is configured for provider {self.provider.provider_id}")
        if model and model != self.provider.model:
            if isinstance(self.provider, Provider) and self.provider.provider_id == "lmstudio":
                return self.provider.for_model(model)
            return Provider(self.provider.provider_id, model=model,
                            env=self.provider._env, timeout=getattr(self.provider, "_timeout_override", None))
        return self.provider


    def _is_running(self, run_id: str) -> bool:
        task = self.tasks.get(run_id)
        return task is not None and not task.done()


    async def _run(self, run_id: str, conversation_id: str, content: str,
                   mode: str, provider: Provider, config: dict[str, Any], task_id) -> None:
        RUN_ID.set(run_id)  # Pending Codex calls belong to the run that opened them.
        THREAD_SCOPE.set((conversation_id, mode, task_id, config.get("agent_profile"),
                          config.get("bound_agent"), bool(config.get("agent_profiles")),
                          run_id if run_id in self._past_chat_search_authorized else None))
        policy = RunPolicy.for_run(mode, task_id, config)
        config = {**config, "_policy": policy,
                  "_deadline": asyncio.get_running_loop().time() + config["budgets"]["seconds"]}

        recovery = config["_recovery"] = self._run_recovery(mode, config, provider)

        try:
            async with asyncio.timeout_at(config["_deadline"]) as recovery.timer:
                await prepare_provider(provider)
                task = await asyncio.to_thread(self._require_task_owned, task_id) if policy.verification and task_id else None
                project_path = task.get("path") if task else None
                snapshot = await asyncio.to_thread(self._session_snapshot, conversation_id, project_path)
                self._session_documents[run_id] = snapshot["documents"]
                self._run_recall[run_id] = await asyncio.to_thread(
                    self._recall_for_run, run_id, content, task.get("repository_id") if task else None, config)
                own = {None, *self.ledger.lineage(run_id)}  # One that belongs to a run holds for it and for what continues it.
                self._run_commitments[run_id] = [item for item in self.ledger.commitments(
                    conversation_id, task_id=task_id, open_only=True, applicable=True) if item["run_id"] in own]
                if task:
                    config = await self._choose_check(run_id, task, config)
                    digest = await asyncio.to_thread(worktree_digest, task["path"])
                    facts = []
                    if config.get("verification"):
                        facts.append(await self._auto_repository_check(run_id, task, config))
                    facts.extend(await self._saved_check_facts(run_id, task, config))
                    config["_verification_memory"] = [fact for fact in facts if fact]
                    self._record_baseline(run_id, task, config, digest, config["_verification_memory"])

                self._run_skills[run_id] = snapshot["skills"]
                if policy.checklist:
                    await self._plan(run_id, provider, content, config)
                if config.get("agent_profiles"):
                    result = await self._run_profile_group(run_id, conversation_id, content, provider,
                                                          config)
                elif mode in ("room", "agent_room"):
                    result = await self._run_room(run_id, conversation_id, content, provider, config)
                else:
                    toolbox = self.toolbox if not task else CodingTools(
                        task["path"], config.get("verification"), config["budgets"]["verification_seconds"],
                        bound_checks=any(item.get("check") for item in self.ledger.criteria(run_id)),
                        sandbox=config.get("sandbox"), private_roots=self._private_roots(),
                        workspace_guard=lambda: self._require_task_owned(task["id"]))
                    if task and (kept := getattr(self.toolbox, "replaced", None)):
                        toolbox.keep_replaced(kept)
                    result = await self._run_chat(run_id, conversation_id, content, provider, config, toolbox,
                                                 agent=config.get("bound_agent"))
                # The loop settled the reply against one checklist snapshot, and nothing awaits between that
                # publish and finishing the run, so the run ends on the same decision the reply was published under.
            ended = self._finish(run_id, "completed", episode=(_safe_episode_text(content, 600),
                                                               _safe_episode_text(result, 1_000)))
            # A goal's step, a thread's task and a lead's news are not the owner's words, and whoever sent them reviews the result.
            if ended == "completed" and not config.get("goal_id") and not config.get("automatic"):
                self._schedule_after_run(run_id, conversation_id, provider, content, result,
                                         task.get("repository_id") if task else None, "completed")
        except asyncio.CancelledError:
            self._finish_cancelled(run_id)
            raise
        except StopRequested:
            self._finish(run_id, "cancelled")
        except RunInactive:
            pass  # Another worker recovered this run; its recorded state stands.
        except (IncompleteRun, ProviderLimit, TimeoutError) as exc:
            ended = self._finish(run_id, "incomplete", error=str(exc) or "Run time budget exhausted")
            if ended == "incomplete" and not config.get("goal_id") and not config.get("automatic"):
                self._schedule_after_run(run_id, conversation_id, provider, content, None, None, "incomplete")
        except Exception as exc:
            try:
                resume_at, notice = await self._later(run_id, config, provider, exc) or (None, "")
            except asyncio.CancelledError:
                self._finish_cancelled(run_id)
                raise
            self._finish(run_id, "failed", error=_safe_error(exc) + notice, resume_at=resume_at)
        finally:
            self._run_commitments.pop(run_id, None)
            self._session_documents.pop(run_id, None)
            self._run_recall.pop(run_id, None)
            self._past_chat_search_authorized.pop(run_id, None)
            self._chars_per_token.pop(run_id, None)
            if self._active_conversations.get(conversation_id) == run_id:
                self._active_conversations.pop(conversation_id, None)


    def _finish(self, run_id, status, *, error=None, episode=None, resume_at=None):
        report, unsaved = self._report_for(run_id), []

        def tell(conn, ended, reason):  # In the same step, or a crash in between would leave the other chat waiting.
            # Work that Horizon is about to continue has not ended yet; resume_due reports it if that does not happen.
            continues = self.auto_resume is not None and ended != "cancelled" and (
                resume_at is not None or ended == "interrupted")
            if not continues:
                conn.execute("SAVEPOINT report")
                try:
                    report(ended, reason, conn)
                except Exception:  # A report that cannot be saved does not change how the work ended.
                    conn.execute("ROLLBACK TO report")
                    unsaved.append((ended, reason))
                conn.execute("RELEASE report")
        ended = self.ledger.finish(run_id, status, error=error, episode=episode, resume_at=resume_at, within=report and tell)
        for ending in unsaved:  # Once more, now by itself. This notes a second failure.
            self._report_back(run_id, *ending)
        self._terminal_runs.add(run_id)
        return ended


    def _finish_cancelled(self, run_id):
        """End a run whose task was cancelled: by someone who asked for it, or because the server is stopping."""
        if run_id in self._cancelled:
            self._finish(run_id, "cancelled")
        else:
            self._finish(run_id, "interrupted", error="Horizon stopped while this run was active")


    def record_outcome(self, run_id: str, outcome: str) -> dict[str, Any] | None:
        """Persist explicit user feedback, draft a skill on success, and count skill use."""
        if outcome not in ("succeeded", "failed"):
            raise ValueError("outcome must be 'succeeded' or 'failed'")
        # Serialize read/transition/accounting so concurrent HTTP retries against this
        # Runtime instance cannot both observe the same previous outcome and count it.
        with self._outcome_lock:
            existing = self.store.get_episode_for_run(run_id)
            if existing and existing.get("outcome") not in ("unrated", outcome):
                raise ValueError(f"episode outcome is already {existing['outcome']}")
            skill_ids = [item["id"] for item in self._skills_for_run(run_id)
                         if item["id"] not in BUILTIN_SKILL_IDS]
            episode = self.store.set_episode_outcome_and_record_skill_uses(
                run_id, outcome, skill_ids
            )
            if episode is None:
                return None
            changed = not existing or existing.get("outcome") != outcome
            # Only a draft created by this call may be queued for a model rewrite; a retried thumbs-up returns
            # the existing draft, which the user may have edited since.
            had_draft = any(item.get("evidence_episode_id") == episode.get("id")
                            for item in self.store.list_skills()) if outcome == "succeeded" else True
            draft = propose_skill(self.store, episode) if outcome == "succeeded" else None
            if draft and changed:
                self._event(run_id, "skill_proposed", {"id": draft.get("id"), "title": draft.get("title")})
            return {"episode": episode, "skill": draft, "draft_created": bool(draft) and not had_draft}


    async def rewrite_draft(self, run_id: str, skill: dict[str, Any] | None) -> dict[str, Any] | None:
        """Ask the run's own model to rewrite a deterministic draft; keep the draft if that fails."""
        if not skill:
            return skill
        try:
            events = self.store.events(run_id, kind="run_started")
            data = (events[0].get("data") or {}) if events else {}
            provider = self._resolve_provider(data.get("provider"), data.get("model"))
            episode = self.store.get_episode_for_run(run_id)
            if episode and (inputs := self.ledger.inputs(run_id) if self.ledger else None):
                # The episode holds a short preview, and a rule worth learning is often at the end of a long request.
                episode = {**episode, "goal": inputs["goal"]}
            improved = await improve_draft(self.store, skill, episode, provider)
        except Exception:
            return skill
        if improved:
            self._event(run_id, "skill_rewritten", {"id": improved.get("id"), "title": improved.get("title")})
        return improved or skill


    def _skills_for_run(self, run_id: str) -> list[dict[str, str]]:
        events = self.store.events(run_id, kind="skill_used")
        return [{"id": str(item["id"]), "title": str(item.get("title", ""))}
                for event in events
                for item in event.get("data", {}).get("skills", [])
                if item.get("id") and item["id"] not in BUILTIN_SKILL_IDS]


    def _persist_message(self, conversation_id: str, message: dict[str, Any],
                         agent: str | None, connection=None) -> dict[str, Any] | None:
        content = message.get("content", "")
        role = message.get("role", "assistant")
        if message.get("tool_calls"):
            role = "assistant_tool_call"
            content = json.dumps(message, ensure_ascii=False)
        elif role == "tool":
            content = json.dumps(message, ensure_ascii=False)
        if role in ("assistant", "assistant_tool_call") and isinstance(content, str):
            content = _sanitize_text(content)
        return self.store.add_message(conversation_id, role, content, agent=agent, connection=connection)


    def _event(self, run_id: str, kind: str, data: dict[str, Any]) -> None:
        self.store.add_event(run_id, kind, data)


    def _task_done(self, run_id: str, conversation_id: str, task: asyncio.Task) -> None:
        if task.cancelled() and run_id not in self._terminal_runs:
            self._finish_cancelled(run_id)
        self._terminal_runs.discard(run_id)
        self.tasks.pop(run_id, None)
        self._cancelled.discard(run_id)
        self._undone_edits = {item: turn for item, turn in self._undone_edits.items() if item[0] != run_id}
        if codex := getattr(self.provider, "codex", None) or getattr(self.provider, "_codex", None):
            codex.release_run(run_id)
        self._past_chat_search_authorized.pop(run_id, None)  # Also clear a task cancelled before entering _run.
        self._run_skills.pop(run_id, None)
        self._turns.pop(run_id, None)
        self._tool_uses.pop(run_id, None)
        self._member_turns = {key: value for key, value in self._member_turns.items() if key[0] != run_id}
        self._member_tool_uses = {key: value for key, value in self._member_tool_uses.items() if key[0] != run_id}
        if self._active_conversations.get(conversation_id) == run_id:
            self._active_conversations.pop(conversation_id, None)
