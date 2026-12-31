"""HTTP entry points shared by the browser workspace and the Horizon CLI."""
from __future__ import annotations

import asyncio
import json
import math
import re
import subprocess
from pathlib import Path

from fastapi import HTTPException, Request, Response

from .coding import command_args, sandbox_profile
from .ledger import budgets_for, encode
from .runtime import _sanitize_json_value
from .monitoring import validate_monitor_config
from .replies import json_reply


CLEARABLE = ("instructions", "provider", "model", "sources", "scan_interval_minutes", "allow_web")
MAX_EXPORT_ARTIFACT_BYTES = 5_000_000


def _merge_budgets(saved, new):
    """Per-mode, per-key merge, so naming one budget does not drop the others."""
    merged = dict(saved)
    for key, value in new.items():
        merged[key] = _merge_budgets(merged[key], value) if isinstance(value, dict) and isinstance(
            merged.get(key), dict) else value
    return merged


def profile_config(body):
    # An explicit null clears an optional field; it is dropped before validation.
    body = {key: value for key, value in body.items() if not (value is None and key in CLEARABLE)}
    if body.keys() - {"provider", "model", "instructions", "budgets", "allow_writes", "allow_web",
                      "sources", "scan_interval_minutes"}:
        raise ValueError("Unknown agent profile field")
    for name, maximum in (("provider", 100), ("model", 300), ("instructions", 4000)):
        if name in body and (not isinstance(body[name], str) or not 1 <= len(body[name].strip()) <= maximum):
            raise ValueError(f"Invalid {name}")
    budgets_for("chat", body.get("budgets", {}))
    if "allow_writes" in body and type(body["allow_writes"]) is not bool:
        raise ValueError("allow_writes must be a boolean")
    if "allow_web" in body and type(body["allow_web"]) is not bool:
        raise ValueError("allow_web must be a boolean")
    return body


def load_agent(store, name):
    with store._connection() as conn:
        row = conn.execute("SELECT config FROM agent_profiles WHERE name=?", (name,)).fetchone()
    return json.loads(row["config"]) if row else None


def stored_writes_on(profile):
    """A stored profile allows writes only when allow_writes is exactly True; a missing key keeps the default."""
    return profile.get("allow_writes", True) is True


def stored_web_on(profile):
    """Unset (missing or null) leaves web to the run; otherwise only exactly True keeps it on."""
    value = profile.get("allow_web")
    return value is None or value is True


def resume_run(store, ledger, runtime, run_id, **options):
    """Resume a stopped run with the stricter of the saved and current permissions: a profile made read-only or
    web-off since the run started keeps its resumed runs that way, for the group members too."""
    saved = (ledger.inputs(run_id) or {}).get("config") or {}
    name = saved.get("agent_profile") or saved.get("bound_agent")
    profile = load_agent(store, name) if name else None
    if name and profile is None:
        raise ValueError(f"Agent profile {name} was deleted; start a new run instead")
    members = {}
    for member in saved.get("agent_profiles") or []:
        current = load_agent(store, member["name"])
        if current is None:
            raise ValueError(f"Agent profile {member['name']} was deleted; start a new run instead")
        members[member["name"]] = current
    return runtime.resume(run_id, read_only=bool(profile) and not stored_writes_on(profile),
                          web_off=bool(profile) and not stored_web_on(profile),
                          member_profiles=members, **options)


def run_config(body, store):
    profile_name = body.get("agent")
    profile = {}
    if profile_name is not None:
        if not isinstance(profile_name, str):
            raise ValueError("Invalid agent profile")
        profile = load_agent(store, profile_name)
        if profile is None:
            raise ValueError("Agent profile not found")
    config = {
        **profile, **({"agent_profile": profile_name} if profile_name is not None else {}), "budgets": {**profile.get("budgets", {}), **validated_budgets(body.get("budgets", {}))},
        "allow_writes": stored_writes_on(profile) and body.get("allow_writes", True),
    }
    config.update({key: body[key] for key in ("tools_allow", "skills_deny") if key in body})
    if type(body.get("allow_web", True)) is not bool:
        raise ValueError("allow_web must be a boolean")
    explicit = [value for value in (profile.get("allow_web"), body.get("allow_web")) if value is not None]
    if explicit:  # Either side may turn web off; unset means "writable runs only" (runtime._web_allowed).
        config["allow_web"] = all(value is True for value in explicit)
    if "memory_overrides" in body:
        keys = body["memory_overrides"]
        if (not isinstance(keys, list) or len(keys) > 50 or
                any(not isinstance(key, str) or not key.strip() or len(key) > 200 for key in keys)):
            raise ValueError("memory_overrides must be a list of memory keys")
        config["memory_overrides"] = list(dict.fromkeys(key.strip() for key in keys))
    if type(body.get("allow_writes", True)) is not bool:
        raise ValueError("allow_writes must be a boolean")
    if "criteria" in body:
        config["criteria"] = plan_items(body["criteria"])
        if body.get("mode") != "coding" and any(isinstance(item, dict) for item in config["criteria"]):
            raise ValueError("Per-criterion checks need a coding task, where they can run")
    if "verification" in body:
        config["verification"] = command_args(body["verification"])
    if body.get("sandbox") is not None:
        if body.get("mode") != "coding":
            raise ValueError("A sandbox profile applies only to coding verification")
        profile = sandbox_profile(body["sandbox"], private_roots=(Path(store.path).resolve().parent,))
        if profile:
            config["sandbox"] = profile
    return config


def plan_items(criteria):
    """Validate an edited checklist: descriptions, optionally each bound to its own approved check."""
    if not isinstance(criteria, list) or not 1 <= len(criteria) <= 6:
        raise ValueError("Provide one to six acceptance criteria, up to 350 characters each")
    items = {}
    for item in criteria:
        check = None
        if isinstance(item, dict):
            if item.keys() - {"description", "check"}:
                raise ValueError("A criterion has only a description and an optional check")
            check = command_args(item["check"]) if item.get("check") is not None else None
            item = item.get("description")
        if not isinstance(item, str) or not item.strip() or len(item) > 350:
            raise ValueError("Provide one to six acceptance criteria, up to 350 characters each")
        key = item.strip()
        entry = {"description": key, "check": check} if check else key
        previous = items.get(key)
        if isinstance(previous, dict) and check and previous["check"] != check:
            raise ValueError(f"Criterion '{key[:80]}' is listed with two different checks")
        if previous is None or isinstance(entry, dict):
            items[key] = entry if not isinstance(previous, dict) else previous
    return list(items.values())


def validated_budgets(overrides):
    budgets_for("chat", overrides)
    return overrides


def install(app, store, ledger, workspaces, runtime, guard, body, valid_id, monitor=None):
    def rows(sql, arguments=()):
        with store._connection() as conn:
            return [dict(row) for row in conn.execute(sql, arguments)]

    @app.get("/api/conversations/{conversation_id}/commitments")
    async def get_commitments(conversation_id: str, task_id: str | None = None, run_id: str | None = None):
        ident = valid_id(conversation_id)
        if store.get_conversation(ident) is None:
            raise HTTPException(404, "Conversation not found")
        task = valid_id(task_id) if task_id else None
        run = valid_id(run_id) if run_id else None
        return {"commitments": ledger.commitments(ident, task_id=task, run_id=run)}

    @app.post("/api/conversations/{conversation_id}/commitments")
    async def add_commitment(conversation_id: str, request: Request):
        guard(request)
        ident = valid_id(conversation_id)
        if store.get_conversation(ident) is None:
            raise HTTPException(404, "Conversation not found")
        data = await body(request)
        if data.keys() - {"text", "task_id", "run_id"}:
            raise HTTPException(422, "Unknown commitment field")
        text = data.get("text")
        if not isinstance(text, str) or not text.strip() or len(text.strip()) > 2000:
            raise HTTPException(422, "text must be non-empty and at most 2000 characters")
        task = valid_id(data["task_id"]) if data.get("task_id") else None
        run = valid_id(data["run_id"]) if data.get("run_id") else None
        if task and not any(item["id"] == task for item in workspaces.tasks()):
            raise HTTPException(422, "Coding task not found")
        if task and not run:
            linked = rows("SELECT 1 FROM runs r JOIN run_inputs i ON i.run_id=r.id "
                          "WHERE r.conversation_id=? AND i.task_id=? LIMIT 1", (ident, task))
            if not linked:
                raise HTTPException(422, "Coding task has no run in this conversation")
        if run:
            record = store.get_run(run)
            if not record or record["conversation_id"] != ident:
                raise HTTPException(422, "Run does not belong to this conversation")
            inputs = ledger.inputs(run) or {}
            run_task = inputs.get("task_id")
            if task:
                if run_task != task:
                    raise HTTPException(422, "Coding task does not belong to this run")
            elif run_task:
                task = run_task
                if workspaces.task(task) is None:
                    raise HTTPException(422, "Coding task not found")
        item = ledger.add_commitment(ident, text.strip(), task_id=task, run_id=run)
        return {"commitment": item}

    @app.patch("/api/conversations/{conversation_id}/commitments/{commitment_id}")
    async def update_commitment(conversation_id: str, commitment_id: str, request: Request):
        guard(request)
        ident, item_id = valid_id(conversation_id), valid_id(commitment_id)
        data = await body(request)
        if not data or data.keys() - {"status", "text"}:
            raise HTTPException(422, "Supply status or text")
        status, text = data.get("status"), data.get("text")
        if status is not None and (not isinstance(status, str) or status not in {"open", "completed", "cancelled"}):
            raise HTTPException(422, "status must be open, completed, or cancelled")
        if text is not None and (not isinstance(text, str) or not text.strip() or len(text.strip()) > 2000):
            raise HTTPException(422, "text must be non-empty and at most 2000 characters")
        if not ledger.update_commitment(ident, item_id, status=status, text=text.strip() if text else text):
            raise HTTPException(404, "Commitment not found")
        return {"commitment": ledger.commitment(ident, item_id)}

    @app.get("/api/selection")
    async def selection():
        value = rows("SELECT value FROM app_preferences WHERE key='conversation'")
        ident = value[0]["value"] if value else None
        return {"conversation_id": ident, "conversation": store.get_conversation(ident) if ident else None}

    @app.put("/api/selection")
    async def select(request: Request):
        guard(request)
        data = await body(request)
        ident = valid_id(data.get("conversation_id"))
        def select(conn):
            if not conn.execute("SELECT 1 FROM conversations WHERE id=? AND id NOT IN "
                                "(SELECT conversation_id FROM archived_conversations)", (ident,)).fetchone():
                raise HTTPException(404, "Open thread not found")
            conn.execute("INSERT INTO app_preferences VALUES ('conversation',?) ON CONFLICT(key) "
                         "DO UPDATE SET value=excluded.value", (ident,))
        store._transaction(select)
        return {"conversation_id": ident, "conversation": store.get_conversation(ident)}

    @app.patch("/api/conversations/{conversation_id}")
    async def update_thread(conversation_id: str, request: Request):
        guard(request)
        ident = valid_id(conversation_id)
        data = await body(request)
        if not data or data.keys() - {"title", "archived"}:
            raise HTTPException(422, "Supply a thread title or archive status")
        title = data.get("title")
        if "title" in data and (not isinstance(title, str) or not 1 <= len(title.strip()) <= 300):
            raise HTTPException(422, "Invalid thread title")
        if "archived" in data and type(data["archived"]) is not bool:
            raise HTTPException(422, "archived must be a boolean")
        leads = getattr(runtime, "leads", None)
        if leads is not None and leads.arc is not None and leads.arc.is_arc(ident):
            raise HTTPException(409, "Arc's chat is permanent, so it keeps its name and place")
        def update(conn):
            if not conn.execute("SELECT 1 FROM conversations WHERE id=?", (ident,)).fetchone():
                raise HTTPException(404, "Thread not found")
            if title:
                conn.execute("UPDATE conversations SET title=? WHERE id=?", (title.strip(), ident))
            if data.get("archived"):
                if conn.execute("SELECT 1 FROM runs WHERE conversation_id=? AND status='running'", (ident,)).fetchone():
                    raise HTTPException(409, "Stop the active run before archiving")
                conn.execute("INSERT OR IGNORE INTO archived_conversations VALUES (?)", (ident,))
                conn.execute("DELETE FROM app_preferences WHERE key='conversation' AND value=?", (ident,))
            elif "archived" in data:
                conn.execute("DELETE FROM archived_conversations WHERE conversation_id=?", (ident,))
        store._transaction(update)
        return {"conversation": store.get_conversation(ident), "archived": bool(rows(
            "SELECT 1 FROM archived_conversations WHERE conversation_id=?", (ident,)))}

    @app.get("/api/agents")
    async def agents():
        from .runtime import AGENT_ROLES
        profiles = rows("SELECT * FROM agent_profiles ORDER BY name")
        statuses = monitor.statuses() if monitor else {}
        rendered = []
        for row in profiles:
            try:
                config = json.loads(row["config"])
            except (ValueError, TypeError):
                config = {}
                status = {"status": "error", "last_checked_at": None,
                          "error": "Invalid stored agent configuration"}
            else:
                status = statuses.get(row["name"])
            rendered.append({**row, "config": config,
                             **({"monitor": status} if monitor else {})})
        return {"agents": rendered,
                "sources": monitor.source_availability() if monitor else {},
                "room_roles": [{"name": name, "instructions": text} for name, text in AGENT_ROLES]}

    @app.put("/api/agents/{name}")
    async def save_agent(name: str, request: Request):
        guard(request)
        if not re.fullmatch("[a-zA-Z0-9_-]{1,60}", name):
            raise HTTPException(422, "Use letters, numbers, underscore or dash in agent names")
        data = await body(request)
        cleared = {key for key in CLEARABLE if isinstance(data, dict) and key in data and data[key] is None}
        try:
            config = dict(profile_config(data))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        def save(conn):
            previous = conn.execute("SELECT config FROM agent_profiles WHERE name=?", (name,)).fetchone()
            if previous:
                saved = json.loads(previous["config"])
                # An update is partial: omitted fields (including allow_writes) keep their stored value.
                for key, value in saved.items():
                    if key not in data and key not in cleared:
                        config[key] = value
                if isinstance(saved.get("budgets"), dict) and isinstance(config.get("budgets"), dict):
                    config["budgets"] = _merge_budgets(saved["budgets"], config["budgets"])
            validate_monitor_config(config)
            conn.execute("INSERT INTO agent_profiles VALUES (?,?) ON CONFLICT(name) DO UPDATE SET config=excluded.config",
                         (name, encode(config)))
        try:
            store._transaction(save)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"name": name, "config": config}

    @app.delete("/api/agents/{name}")
    async def delete_agent(name: str, request: Request):
        guard(request)
        if not store._transaction(lambda c: c.execute("DELETE FROM agent_profiles WHERE name=?", (name,)).rowcount):
            raise HTTPException(404, "Agent profile not found")
        return {"deleted": True}

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        ident = valid_id(run_id)
        detail = ledger.detail(ident)
        if detail is None:
            raise HTTPException(404, "Run not found")
        final = next((event["data"] for event in reversed(store.events(ident, kind="message"))
                      if event["data"].get("role") == "assistant"
                      and isinstance(event["data"].get("content"), str)), None)
        detail["final_result"] = ({"role": "assistant", "content": final["content"],
                                   "has_tool_calls": bool(final.get("tool_calls"))} if final else None)
        return json_reply(detail)

    @app.get("/api/runs/{run_id}/artifacts/{step_id}")
    async def artifact(run_id: str, step_id: str):
        result = ledger.artifact(valid_id(run_id), valid_id(step_id))
        if result is None:
            raise HTTPException(404, "No separate output is stored for this step. A short result is in the "
                                     "run's own details: horizon run show RUN")
        return {"artifact": result}

    @app.post("/api/runs/{run_id}/resume")
    async def resume(run_id: str, request: Request):
        guard(request)
        search_options = {}
        if (request.headers.get("content-type") or request.headers.get("content-length") not in (None, "0")
                or request.headers.get("transfer-encoding")):
            payload = await body(request)
            if "past_chat_search" in payload:
                from .session_context import past_chat_scope
                try:
                    scope = past_chat_scope(payload["past_chat_search"])
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
                search_options = {"past_chat_search": {"scope": scope}, "owner_authorized": True}
        try:
            run_id = valid_id(run_id)
            if store.get_run(run_id) is None:
                raise HTTPException(404, "Run not found")
            goal_id = ((ledger.inputs(run_id) or {}).get("config") or {}).get("goal_id")
            goals = getattr(runtime, "goals", None)
            if goal_id and goals is not None and (goal := goals.get(goal_id)) and goal["status"] in ("active", "waiting", "paused"):
                raise ValueError("This run is a step of a goal, which does it again by itself. Go on with the goal instead")
            return {"run": resume_run(store, ledger, runtime, run_id, **search_options)}
        except HTTPException:
            raise
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/conversations/{conversation_id}/runs")
    def conversation_runs(conversation_id: str, limit: int = 50):
        conversation_id = valid_id(conversation_id)
        if store.get_conversation(conversation_id) is None:
            raise HTTPException(404, "Conversation not found")
        everything = list(reversed(store.runs(conversation_id)))
        runs = everything[:max(1, min(limit, 500))]
        history, digests = [], {}
        for run in runs:
            inputs = ledger.inputs(run["id"]) or {}
            criteria = ledger.criteria(run["id"], digests)
            history.append({**run, "provider": inputs.get("provider"), "parent_id": inputs.get("parent_id"),
                            "goal": next((line.strip()[:120] for line in (inputs.get("goal") or "").splitlines() if line.strip()), None),
                            "task_id": inputs.get("task_id"), "criteria": len(criteria),
                            "criteria_verified": sum(item["status"] == "verified" for item in criteria)})
        return json_reply({"runs": history, "total": len(everything)})

    @app.get("/api/runs/{run_id}/export")
    async def export_run(run_id: str):
        """Everything recorded about a run and its predecessors, for comparing attempts offline."""
        run_id = valid_id(run_id)
        if store.get_run(run_id) is None:
            raise HTTPException(404, "Run not found")
        # Goals and command arguments are stored verbatim; anything shaped like a credential is redacted.
        def build():
            remaining = MAX_EXPORT_ARTIFACT_BYTES
            lineage = []
            for origin in ledger.lineage(run_id):
                detail = ledger.detail(origin)
                artifacts, omitted = {}, []
                for step in detail["steps"]:
                    artifact = ledger.artifact(origin, step["id"])
                    if artifact is None:
                        continue
                    safe_artifact = _sanitize_json_value(artifact, 0)
                    encoded = json.dumps(safe_artifact, ensure_ascii=False, default=str).encode("utf-8")
                    if len(encoded) > remaining:
                        omitted.append(step["id"])
                        continue
                    artifacts[step["id"]] = safe_artifact
                    remaining -= len(encoded)
                entry = {**detail, "events": store.events(origin), "artifacts": artifacts}
                if omitted:
                    entry["artifacts_omitted"] = {"step_ids": omitted, "reason": "size_limit",
                                                  "limit_bytes": MAX_EXPORT_ARTIFACT_BYTES}
                lineage.append(entry)
            return json.dumps(_sanitize_json_value({"format": "horizon-run-export/1", "lineage": lineage}, 0),
                              ensure_ascii=False, default=str)
        # Reading, redacting and encoding a long history happen off the event loop.
        return Response(await asyncio.to_thread(build), media_type="application/json")

    @app.post("/api/plan/draft")
    async def draft_plan(request: Request):
        guard(request)
        data = await body(request)
        goal = data.get("content")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 100_000:
            raise HTTPException(422, "Provide the task text to plan")
        provider_id, model = data.get("provider"), data.get("model")
        if provider_id is not None and (not isinstance(provider_id, str) or len(provider_id) > 100):
            raise HTTPException(422, "Invalid provider")
        if model is not None and (not isinstance(model, str) or not model or len(model) > 300):
            raise HTTPException(422, "Invalid model")
        try:
            return await runtime.draft_criteria(goal, provider_id, model)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/runs/{run_id}/coverage")
    def coverage(run_id: str):
        run_id = valid_id(run_id)
        if store.get_run(run_id) is None:
            raise HTTPException(404, "Run not found")
        return ledger.coverage(run_id)

    @app.get("/api/runs/{run_id}/uncertain")
    async def uncertain(run_id: str):
        run_id = valid_id(run_id)
        if store.get_run(run_id) is None:
            raise HTTPException(404, "Run not found")
        return {"steps": ledger.uncertain_steps(run_id)}

    @app.post("/api/runs/{run_id}/steps/{step_id}/resolution")
    async def resolve_step(run_id: str, step_id: str, request: Request):
        guard(request)
        data = await body(request)
        note = data.get("note", "")
        if not isinstance(note, str):
            raise HTTPException(422, "Note must be text")
        try:
            result = ledger.resolve_step(valid_id(run_id), valid_id(step_id), data.get("outcome"), note)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if result is None:
            raise HTTPException(404, "Step not found")
        return {"step": result}

    @app.get("/api/coding/reconcile")
    async def reconcile_report():
        return {"report": getattr(app.state, "reconcile_report", None)}

    @app.get("/api/repositories")
    async def repositories():
        return {"repositories": workspaces.repositories()}

    @app.post("/api/repositories")
    async def register(request: Request):
        guard(request)
        data = await body(request)
        path = data.get("path")
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise HTTPException(422, "Provide a local Git repository path")
        return {"repository": await git_action(workspaces.register, path)}

    @app.get("/api/coding/tasks")
    async def tasks():
        return {"tasks": workspaces.tasks()}

    @app.post("/api/coding/tasks")
    async def create_task(request: Request):
        guard(request)
        data = await body(request)
        return {"task": await git_action(workspaces.create, valid_id(data.get("repository_id")))}

    @app.get("/api/coding/tasks/{task_id}")
    async def get_task(task_id: str):
        task = workspaces.task(valid_id(task_id))
        if task is None:
            raise HTTPException(404, "Coding workspace not found")
        return {"task": task}

    @app.get("/api/coding/tasks/{task_id}/review")
    async def review(task_id: str, request: Request):
        guard(request)
        result = await git_action(workspaces.review, valid_id(task_id))
        if result is None:
            raise HTTPException(404, "Coding workspace not found")
        return result

    @app.post("/api/coding/cleanup")
    async def cleanup(request: Request):
        guard(request)
        data = await body(request)
        days = data.get("days", 7)
        if isinstance(days, bool) or not isinstance(days, (int, float)) or days < 0:
            raise HTTPException(422, "days must be a non-negative number")
        try:
            finite = math.isfinite(days)
        except OverflowError:
            finite = False
        if not finite:
            raise HTTPException(422, "days must be a finite non-negative number")
        return {"report": await git_action(workspaces.cleanup, days)}

    @app.post("/api/coding/tasks/{task_id}/decision")
    async def decision(task_id: str, request: Request):
        guard(request)
        data = await body(request)
        value = data.get("decision")
        if value not in ("accepted", "discarded"):
            raise HTTPException(422, "Decision must be accepted or discarded")
        if value == "discarded" and data.get("confirm") is not True:
            raise HTTPException(400, "Discarding needs confirmation: send confirm=true")
        result = await git_action(workspaces.decide, valid_id(task_id), value, data.get("digest"))
        if result is None:
            raise HTTPException(404, "Coding workspace not found")
        return {"task": result}


async def git_action(action, *args):
    try:
        return await asyncio.to_thread(action, *args)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(409, str(exc)) from None
