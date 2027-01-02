"""Loopback HTTP API for the Horizon local workspace."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import sqlite3
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers, MutableHeaders

from . import ade_api, fence
from .ade_api import resume_run
from .coding import Workspaces, git
from .common import switched_on
from .embeddings import default_embedder
from . import goals as goal_work
from . import leads as lead_work
from . import teamchat, teamtalk
from .ledger import Ledger
from .monitoring import AgentMonitor
from .provider_usage import read_usage
from .providers import PROVIDER_LABELS, ProviderError
from .replies import json_reply
from .errors import RunBusyError
from .runtime_recovery import auto_resume_enabled
from .schedules import ProviderDown, Schedules, install as install_schedules
from .skilltests import SkillTester
from .session_context import DOCUMENT_LIMIT, DOCUMENTS, past_chat_scope, read_owner_document, read_owner_document_to_change, write_owner_document
from .store import MemoryPromotionUnavailable, Store, skill_test_passed
from .tools import Toolbox
from .workbench import Workbench

MAX_JSON_BYTES = 1_000_000
MAX_TEXT_CHARS = 100_000
VALID_MODES = {"chat", "agent_room", "coding"}
EPISODE_OUTCOMES = {"succeeded", "failed"}
SKILL_STATUSES = {"draft", "active", "paused", "rejected"}
SKILL_FIELDS = {"title": 200, "description": 2000, "instructions": 20_000}
REWRITE_SECONDS = 120
MEMORY_PRUNE_INTERVAL = 24 * 60 * 60
SOURCE_WEB = Path(__file__).resolve().parent.parent / "web"


def state_root():
    if (SOURCE_WEB / "index.html").is_file():
        return SOURCE_WEB.parent / ".horizon"
    path = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(path) / "horizon"


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    host = host.strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _host_name(value: str) -> str:
    """The Host header without its port."""
    if value.startswith("[") and "]" in value:
        return value[1:value.index("]")]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class LoopbackOnly:
    """Refuses requests for another host, and keeps every page out of frames."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_guarded(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Frame-Options"] = "DENY"
                headers["Content-Security-Policy"] = "frame-ancestors 'none'"
            await send(message)

        app = self.app
        if not _is_loopback(_host_name(Headers(scope=scope).get("host", ""))):
            app = JSONResponse({"detail": "Host must be loopback"}, status_code=400)
        await app(scope, receive, send_guarded)


def _valid_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(400, "Invalid id") from None


def _run_request_fingerprint(body: dict[str, Any]) -> str:
    payload = {key: value for key, value in body.items() if key != "request_id"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _turned_off(body: dict[str, Any]) -> tuple[str, ...]:
    """What this message turns off."""
    for name in ("allow_writes", "allow_web"):
        if type(body.get(name, True)) is not bool:
            raise HTTPException(422, f"{name} must be a boolean")
    return tuple(name for name in ("allow_writes", "allow_web") if body.get(name) is False)


def _refuse_limits(body: dict[str, Any], where: str, *also: str) -> None:
    """A limit that would not be kept is refused, so that nobody relies on it."""
    if given := [name for name in ("tools_allow", "skills_deny", "budgets", *also) if body.get(name) is not None]:
        raise HTTPException(422, f"{where} sets its own {', '.join(given)}, so this was not sent. Send it without that limit "
                                 "or use a regular chat")


async def _body(request: Request) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")
    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > MAX_JSON_BYTES:
                raise HTTPException(413, "Request body too large")
        except ValueError:
            raise HTTPException(400, "Invalid content length") from None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_JSON_BYTES:
            raise HTTPException(413, "Request body too large")
        chunks.append(chunk)
    data = b"".join(chunks)

    def reject_constant(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    try:
        result = json.loads(data, parse_constant=reject_constant)
    except RecursionError:
        raise HTTPException(422, "JSON body is nested too deeply") from None
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid JSON") from None
    if not isinstance(result, dict):
        raise HTTPException(400, "JSON body must be an object")
    pending = [result]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise HTTPException(422, "JSON strings must not contain lone surrogates") from None
        elif isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return result


def _write_guard(request: Request) -> None:
    host_value = request.headers.get("host", "")
    if not _is_loopback(_host_name(host_value)):
        raise HTTPException(403, "Writes are available only from a loopback host")
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme != request.url.scheme or not _is_loopback(parsed.hostname):
            raise HTTPException(403, "Writes require a loopback origin")
        if parsed.netloc.lower() != host_value.lower():
            raise HTTPException(403, "Origin and Host must match")


def _runtime_instance(store: Store, toolbox: Toolbox, registry: Any, workspaces) -> Any:
    try:
        from .runtime import Runtime
        return Runtime(store, toolbox, registry, workspaces=workspaces)
    except ImportError as exc:
        raise RuntimeError("Horizon runtime is not available") from exc


def _sse_frame(event):
    payload = json.dumps({key: event[key] for key in ("id", "kind", "data")}, ensure_ascii=False)
    return f"id: {event['id']}\nevent: message\ndata: {payload}\n\n"


async def _stream_run_events(store: Store, request: Request, run_id: str, cursor: int):
    with store.run_event_notifications(run_id) as wake:
        while True:
            wake.clear()
            if events := store.events(run_id, after=cursor):
                cursor = events[-1]["id"]
                yield "".join(map(_sse_frame, events))  # Together, because each part sent costs time here and in the page.

            current = store.get_run(run_id)
            if current is None or current["status"] != "running":
                # Drain terminal events committed while the prior batch was being sent.
                if events := store.events(run_id, after=cursor):
                    yield "".join(map(_sse_frame, events))
                break
            if await request.is_disconnected():
                break
            try:
                async with asyncio.timeout(1):
                    await wake.wait()
            except TimeoutError:
                # Catch writes from another store instance and check for disconnects.
                pass


def create_app(db_path: str | Path | None = None, workspace: str | Path | None = None,
               registry: Any = None, runtime: Any = None, port: int = 0) -> FastAPI:
    """``port`` is where the app will be served. Agents get a terminal only if it is known (0 is any free one) and can
    be closed to their commands."""
    data = state_root()
    database = Path(db_path) if db_path is not None else Path(os.environ.get("HORIZON_DB", data / "dev-v1.sqlite3"))
    workdir = Path(workspace) if workspace is not None else Path(os.environ.get("HORIZON_WORKSPACE", data / "workspace"))
    terminal = switched_on("HORIZON_ALLOW_TERMINAL", default=False) and port > 0 and fence.available()
    run_code = switched_on("HORIZON_ALLOW_RUN_CODE", default=False)
    store = Store(database, embedder=default_embedder())
    ledger = Ledger(store)
    monitor = AgentMonitor(store)
    worktrees_root = database.resolve().parent / "worktrees"
    workspaces = Workspaces(store, worktrees_root, database=database)
    workdir.mkdir(parents=True, exist_ok=True)
    guarded = workspaces.protected_paths()
    resolved_workdir = workdir.resolve()
    if any(resolved_workdir == item or resolved_workdir.is_relative_to(item) or item.is_relative_to(resolved_workdir)
           for item in guarded):
        raise ValueError("The workspace must not contain or sit inside Horizon's database or worktrees")
    toolbox = Workbench(workdir, allow_terminal=terminal, protected=guarded, allow_run_code=run_code)
    toolbox.closed_port = port
    toolbox.keep_replaced(database.resolve().parent / "replaced-files")
    if registry is None:
        try:
            from .providers import ProviderRegistry
            registry = ProviderRegistry()
        except ImportError:
            registry = None
    if runtime is None and registry is not None:
        runtime = _runtime_instance(store, toolbox, registry, workspaces)
    codex = getattr(registry, "codex", None)
    provider_ids = tuple(provider_id for provider_id in PROVIDER_LABELS if provider_id != "codex" or codex is not None)

    background: set[asyncio.Task] = set()
    skill_tester = SkillTester(store, database) if runtime is not None else None
    goals = goal_driver = None
    if getattr(runtime, "ledger", None) and goal_work.enabled():
        goals = goal_work.Goals(store)
        goal_driver = goal_work.GoalDriver(goals, runtime, read_usage=getattr(codex, "usage", None))
        runtime.goals = goals
    leads = supervisor = None
    if getattr(runtime, "ledger", None) and lead_work.enabled():
        leads = lead_work.Leads(store, runtime)
        supervisor = lead_work.Supervisor(leads, read_usage=getattr(codex, "usage", None))
        runtime.leads = leads
        if goal_driver:
            leads.goal_answered = goal_driver.wake
    room = keeper = None
    if getattr(runtime, "ledger", None) and teamchat.enabled():
        room = teamtalk.TeamTalk(store, runtime)
        keeper = teamchat.Keeper(room, teamtalk.Answers(room))
        runtime.room = room
    schedules = Schedules(store, leads=leads, read_usage=getattr(codex, "usage", None)) if getattr(runtime, "ledger", None) else None

    def schedule_rewrite(rewrite, run_id: str, skill: dict[str, Any]) -> None:
        """Rewrite a draft skill with the run's model in the background; failures are logged, never raised."""
        async def job():
            try:
                await asyncio.wait_for(rewrite(run_id, skill), timeout=REWRITE_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.getLogger("horizon.api").warning("Skill draft rewrite failed for run %s: %s", run_id,
                                                         type(exc).__name__)
        task = asyncio.create_task(job())
        background.add(task)
        task.add_done_callback(background.discard)

    async def prune_memory_history():
        try:
            await asyncio.to_thread(store.prune_memory_history)
        except Exception:
            logging.getLogger("horizon.api").warning("Memory history cleanup failed", exc_info=True)

    async def maintain_memory_history():
        while True:
            await asyncio.sleep(MEMORY_PRUNE_INTERVAL)
            await prune_memory_history()

    async def stop(*tasks):
        """Cancel these tasks and wait for them to end. None stands for one that was never started."""
        started = [task for task in tasks if task]
        for task in started:
            task.cancel()
        await asyncio.gather(*started, return_exceptions=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ledger.recover()
        if runtime is not None and hasattr(runtime, "resume_due") and auto_resume_enabled():
            runtime.auto_resume = lambda run_id: resume_run(store, ledger, runtime, run_id, planned=True)
        await prune_memory_history()
        try:
            app.state.reconcile_report = workspaces.reconcile()
        except Exception as exc:  # Startup must not fail because a worktree is in a bad state.
            app.state.reconcile_report = {"errors": [{"error": type(exc).__name__}]}
        monitor_task = asyncio.create_task(monitor.run())
        memory_task = asyncio.create_task(maintain_memory_history())
        lease_task = (asyncio.create_task(runtime.watch_leases())
                      if runtime is not None and hasattr(runtime, "watch_leases") and getattr(runtime, "ledger", None)
                      else None)
        tester_task = asyncio.create_task(skill_tester.run()) if skill_tester and skill_tester.enabled() else None
        goal_task = asyncio.create_task(goal_driver.run()) if goal_driver else None
        lead_task = asyncio.create_task(supervisor.run()) if supervisor else None
        room_task = asyncio.create_task(keeper.run()) if keeper else None
        schedule_task = asyncio.create_task(schedules.run()) if schedules else None
        yield
        await stop(schedule_task)
        await stop(goal_task)  # Before the runs are stopped below, so their steps start again next time.
        await stop(lead_task, room_task)
        await stop(tester_task)
        await stop(*background)
        await stop(monitor_task, memory_task, lease_task)
        try:
            if runtime is not None:
                await stop(*getattr(runtime, "tasks", {}).values())
                if hasattr(runtime, "close"):
                    await runtime.close()
        finally:
            try:
                if codex:
                    await codex.close()
            finally:
                store.close()

    app = FastAPI(title="Horizon", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.toolbox = store, toolbox
    app.state.registry, app.state.runtime = registry, runtime
    app.state.ledger, app.state.workspaces = ledger, workspaces
    app.state.workspace = workdir.resolve()
    outcome_locks: dict[str, asyncio.Lock] = {}

    app.add_middleware(LoopbackOnly)

    @app.exception_handler(sqlite3.OperationalError)
    async def database_busy(request: Request, exc: sqlite3.OperationalError):
        if "locked" not in str(exc) and "busy" not in str(exc):
            raise exc
        return JSONResponse({"detail": "Horizon's database is busy. Try again in a moment"}, status_code=503,
                            headers={"Retry-After": "1"})

    @app.get("/api/config")
    async def config(refresh: bool = False):
        default_provider = "ollama"
        preferred = store.preferred_model()
        if registry is not None:
            try:
                default_profile = registry.get_profile()
                if isinstance(default_profile, dict) and default_profile.get("id") in provider_ids:
                    default_provider = default_profile["id"]
            except Exception:
                pass

        async def describe(provider_id):
            profile, models = {}, []
            if provider_id == "codex":
                profile = await codex.describe(refresh=refresh)
                models = profile["models"]
            elif registry is not None:
                try:
                    profile = registry.get_profile(provider_id)
                    models = await registry.discover_models(provider_id)
                except Exception:
                    profile, models = {}, []
            resolve = getattr(registry, "resolve", None)
            if (provider_id == "lmstudio" and resolve and profile.get("configured")
                    and preferred.get("provider") == provider_id):
                try:
                    profile = resolve(provider_id, preferred["model"]).get_profile()
                except ValueError:
                    pass
            default_model = profile.get("model", "")
            if preferred.get("provider") == provider_id and profile.get("configured"):
                default_model = preferred["model"]
            if default_model and default_model not in models:
                models = [default_model, *models]
            return {"id": provider_id, "label": PROVIDER_LABELS[provider_id], "models": models,
                    "default_model": default_model, "configured": bool(profile.get("configured")),
                    **({"model_profile": profile["model_profile"]}
                       if provider_id == "lmstudio" and "model_profile" in profile else {}),
                    **{key: profile[key] for key in ("connection", "detail", "model_details", "usage")
                       if key in profile}}

        providers = await asyncio.gather(*(describe(provider_id) for provider_id in provider_ids))
        if any(p["id"] == preferred.get("provider") and p["configured"] for p in providers):
            default_provider = preferred["provider"]
        return {"providers": providers, "default_provider": default_provider, "workspace": str(app.state.workspace), "terminal_enabled": terminal}

    usage_lock = asyncio.Lock()

    @app.post("/api/providers/usage")
    async def provider_usage(request: Request):
        _write_guard(request)
        if usage_lock.locked():
            raise HTTPException(429, "Usage is already being refreshed. Try again in a moment.")
        async with usage_lock:
            return JSONResponse(await read_usage(codex), headers={"Cache-Control": "no-store"})

    @app.post("/api/providers/codex/login")
    async def start_codex_login(request: Request):
        _write_guard(request)
        if codex is None:
            raise HTTPException(503, "Codex is unavailable")
        try:
            url = await codex.start_login()
        except ProviderError as exc:
            raise HTTPException(503, str(exc)) from None
        return {"url": url}

    @app.get("/api/providers/codex/login")
    async def codex_login_status():
        if codex is None:
            raise HTTPException(503, "Codex is unavailable")
        return codex.login_status()

    async def validate_model(data):
        provider_id, model = data.get("provider"), data.get("model")
        if not isinstance(provider_id, str) or provider_id not in provider_ids or not isinstance(model, str) or not 1 <= len(model.strip()) <= 300:
            raise HTTPException(422, "Provide a supported provider and model ID")
        try:
            if provider_id == "codex" and codex is not None:
                profile = await codex.describe()
            elif registry is not None:
                resolve = getattr(registry, "resolve", None)
                profile = (resolve(provider_id, model.strip()).get_profile() if provider_id == "lmstudio" and resolve
                           else registry.get_profile(provider_id))
            else:
                raise ValueError("Provider is unavailable")
            if not profile.get("configured"):
                if profile.get("connection") == "unavailable":
                    raise ProviderDown(422, profile.get("detail") or "Provider is unavailable")
                raise ValueError(profile.get("detail") or "Provider is unavailable")
        except (AttributeError, ValueError) as exc:
            raise HTTPException(422, str(exc) if isinstance(exc, ValueError) else "Provider is unavailable") from None
        return {"provider": provider_id, "model": model.strip()}

    async def choose_model(conversation_id, provider_id, model):
        """The provider and model for new work: as asked, else the conversation's, else the workspace default."""
        choices = [ledger.conversation_model(conversation_id) if conversation_id else {}, store.preferred_model()]
        if not provider_id:
            provider_id = next((choice["provider"] for choice in choices if choice.get("provider")), None) \
                or registry.get_profile()["id"]
        if not model:
            model = next((choice["model"] for choice in choices
                          if choice.get("provider") == provider_id and choice.get("model")), None)
        if not model:
            model = ((await codex.describe())["model"] or codex.model) if provider_id == "codex" and codex is not None \
                else registry.get_profile(provider_id)["model"]
        return await validate_model({"provider": provider_id, "model": model})

    @app.put("/api/models/default")
    async def set_default_model(request: Request):
        _write_guard(request)
        data = await validate_model(await _body(request))
        store._transaction(lambda conn: conn.execute(
            "INSERT INTO app_preferences VALUES ('model',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(data),)))
        return data

    @app.get("/api/conversations")
    def list_conversations(request: Request, include_archived: bool = False):
        with store._connection() as conn:
            conn.execute("BEGIN")
            archived = {row["conversation_id"] for row in conn.execute("SELECT * FROM archived_conversations")}
            items = store.list_conversations(archived=include_archived, connection=conn)
        return json_reply({"conversations": [{**item, "archived": item["id"] in archived} for item in items]}, request)

    @app.get("/api/workspace/startup")
    def workspace_startup(message_limit: int = Query(60, ge=1, le=200)):
        with store._connection() as conn:
            conn.execute("BEGIN")
            conversations = store.list_conversations(archived=False, connection=conn)
            preference = conn.execute("SELECT value FROM app_preferences WHERE key='conversation'").fetchone()
            selected = next((item for item in conversations if preference and item["id"] == preference["value"]),
                            conversations[0] if conversations else None)
            detail = paged_conversation(conn, selected, message_limit) if selected else None
        return json_reply({"conversations": conversations, "selected": detail})

    @app.post("/api/conversations")
    async def create_conversation(request: Request):
        _write_guard(request)
        body = await _body(request)
        if body.keys() - {"title", "mode", "agents", "reuse_empty"}:
            raise HTTPException(422, "Unknown conversation field")
        title, mode = body.get("title", "New conversation"), body.get("mode", "chat")
        if not isinstance(title, str) or len(title) > 300:
            raise HTTPException(422, "title must be a string up to 300 characters")
        if not isinstance(mode, str):
            raise HTTPException(422, "Invalid mode")
        agents = body.get("agents", [])
        if (not isinstance(agents, list) or len(agents) > 20
                or any(not isinstance(name, str) or not name for name in agents)
                or len(set(agents)) != len(agents)):
            raise HTTPException(422, "agents must be a list of unique profile names")
        reuse_empty = body.get("reuse_empty", False)
        if type(reuse_empty) is not bool:
            raise HTTPException(422, "reuse_empty must be a boolean")
        if agents:
            mode = "chat" if len(agents) == 1 else "agent_room"
        else:
            mode = "agent_room" if mode == "room" else mode
        if mode not in VALID_MODES:
            raise HTTPException(422, "Invalid mode")
        try:
            conversation = store.create_conversation(title, mode, agents, reuse_empty=reuse_empty)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"conversation": conversation}

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: str, message_limit: int | None = Query(None, ge=1, le=200),
                     before_message: str | None = None):
        conversation_id = _valid_id(conversation_id)
        if message_limit is None:
            if before_message is not None:
                raise HTTPException(422, "Provide message_limit when paging messages")
            item = store.get_conversation(conversation_id)
            if item is None:
                raise HTTPException(404, "Conversation not found")
            with store._connection() as conn:
                archived = is_archived(conn, conversation_id)
            return json_reply({"conversation": item, "archived": archived, "model_selection": ledger.conversation_model(conversation_id),
                               "messages": store.messages(conversation_id), "runs": store.runs(conversation_id)})
        before_message = _valid_id(before_message) if before_message is not None else None
        with store._connection() as conn:
            # Reconnecting clients need a consistent transcript, run state, and replay boundary.
            conn.execute("BEGIN")
            item = store.get_conversation(conversation_id, connection=conn)
            if item is None:
                raise HTTPException(404, "Conversation not found")
            return json_reply(paged_conversation(conn, item, message_limit, before_message))

    def is_archived(conn, conversation_id):
        return conn.execute("SELECT 1 FROM archived_conversations WHERE conversation_id=?",
                            (conversation_id,)).fetchone() is not None

    def paged_conversation(conn, item, message_limit, before_message=None):
        conversation_id = item["id"]
        model_selection = ledger.conversation_model(conversation_id, connection=conn)
        try:
            messages, has_more = store.message_page(conn, conversation_id, message_limit, before_message)
        except KeyError:
            raise HTTPException(404, "History cursor not found in this conversation") from None
        latest = store.latest_run(conversation_id, connection=conn)
        event_cursor = 0
        if latest and latest["status"] == "running":
            row = conn.execute("SELECT id FROM events WHERE run_id=? ORDER BY id DESC LIMIT 1",
                               (latest["id"],)).fetchone()
            if row:
                event_cursor = row["id"]
        return {"conversation": item, "archived": is_archived(conn, conversation_id), "model_selection": model_selection,
                "messages": messages, "runs": [latest] if latest else [], "history": {"has_more": has_more,
                "before": messages[0]["id"] if has_more else None, "event_cursor": event_cursor}}

    @app.put("/api/conversations/{conversation_id}/model")
    async def set_conversation_model(conversation_id: str, request: Request):
        _write_guard(request)
        conversation_id = _valid_id(conversation_id)
        conversation = store.get_conversation(conversation_id)
        if conversation is None:
            raise HTTPException(404, "Conversation not found")
        choice = await validate_model(await _body(request))
        ledger.set_conversation_model(conversation_id, choice)
        return choice

    @app.post("/api/conversations/{conversation_id}/runs/validate")
    async def validate_run_inputs(conversation_id: str, request: Request):
        """Validate a coding-run payload before the CLI reserves a worktree for it."""
        _write_guard(request)
        ident = _valid_id(conversation_id)
        conversation = store.get_conversation(ident)
        if conversation is None:
            raise HTTPException(404, "Conversation not found")
        if conversation.get("agents"):
            raise HTTPException(422, "Saved agent conversations cannot use coding tasks")
        if runtime is None:
            raise HTTPException(503, "Runtime is unavailable")
        data = await _body(request)
        content = data.get("content")
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_TEXT_CHARS:
            raise HTTPException(422, "content must be non-empty and at most 100000 characters")
        if data.get("mode", "coding") != "coding":
            raise HTTPException(422, "Coding run validation requires mode 'coding'")
        provider_id, model = data.get("provider"), data.get("model")
        if provider_id is not None and (not isinstance(provider_id, str) or provider_id not in provider_ids):
            raise HTTPException(422, "Invalid provider")
        if model is not None and (not isinstance(model, str) or not model or len(model) > 300):
            raise HTTPException(422, "Invalid model")
        if data.get("task_id") is not None:
            raise HTTPException(422, "Do not provide a task_id during preflight validation")
        try:
            ade_api.run_config({**data, "mode": "coding"}, store)
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(422, str(exc) or "Invalid run request") from None
        return {"valid": True}

    @app.post("/api/conversations/{conversation_id}/runs")
    async def start_run(conversation_id: str, request: Request):
        _write_guard(request)
        return await submit_run(_valid_id(conversation_id), await _body(request))

    async def submit_run(conversation_id, body, *, scheduled=None, check_usage=None, expected_leader=None):
        conversation = store.get_conversation(conversation_id)
        if conversation is None:
            raise HTTPException(404, "Conversation not found")
        content = body.get("content")
        search_options = {}
        if "past_chat_search" in body:
            try:
                scope = past_chat_scope(body["past_chat_search"])
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            # Only this guarded local owner entry point supplies the owner assertion.
            search_options = {"past_chat_search": {"scope": scope}, "owner_authorized": True}
        request_id = _valid_id(body["request_id"]) if body.get("request_id") is not None else None
        request_fingerprint = _run_request_fingerprint(body) if request_id else None
        expected_run_id = _valid_id(body["expected_run_id"]) if body.get("expected_run_id") is not None else None
        if expected_run_id and not request_id:
            raise HTTPException(422, "expected_run_id requires request_id")
        if request_id and getattr(runtime, "ledger", None):
            try:
                existing = runtime.ledger.request_run(request_id, conversation_id, request_fingerprint)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if existing is not None:
                return {"run": existing}
        parent_id = _valid_id(body["parent_id"]) if body.get("parent_id") is not None else None
        provider_id, model = body.get("provider"), body.get("model")
        members = conversation.get("agents", [])
        if members:
            bound_mode = "agent_room" if len(members) > 1 else "chat"
            requested_mode = body.get("mode")
            if requested_mode is not None:
                requested_mode = "agent_room" if requested_mode == "room" else requested_mode
                if requested_mode != bound_mode:
                    raise HTTPException(422, f"This saved agent conversation only supports mode '{bound_mode}'")
            if body.get("task_id") is not None:
                raise HTTPException(422, "Saved agent conversations cannot use coding tasks; start a separate coding conversation")
            mode = bound_mode
        else:
            mode = body.get("mode", conversation["mode"])
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_TEXT_CHARS:
            raise HTTPException(422, "content must be non-empty and at most 100000 characters")
        if not isinstance(mode, str):
            raise HTTPException(422, "Invalid mode")
        mode = "agent_room" if mode == "room" else mode
        if mode not in VALID_MODES:
            raise HTTPException(422, "Invalid mode")
        if provider_id is not None and (not isinstance(provider_id, str) or len(provider_id) > 100):
            raise HTTPException(422, "Invalid provider")
        if model is not None and (not isinstance(model, str) or not model or len(model) > 300):
            raise HTTPException(422, "Invalid model")
        if runtime is None:
            raise HTTPException(503, "Runtime is unavailable")
        if leads and (thread := leads.thread_in(conversation_id)):
            if scheduled:
                raise HTTPException(422, "Lead worker threads cannot be scheduled")
            # The owner writes to a thread directly: it goes to that thread's worker, whatever the page has selected.
            _refuse_limits(body, "A thread", "agent")
            try:
                return {"run": leads.launch(thread, content, request_id=request_id, fingerprint=request_fingerprint, owner=True,
                                            without=_turned_off(body), expected_run_id=expected_run_id)}
            except RunBusyError:
                raise HTTPException(409, "A run is already active for this conversation") from None
            except ProviderError as exc:
                raise HTTPException(503, str(exc)) from None
            except (ValueError, OSError) as exc:
                raise HTTPException(422, str(exc)) from None
        lead = leads.lead(conversation_id) if leads else None
        leading = lead is not None
        if scheduled and (lead["leader"] if leading else None) != expected_leader:
            raise HTTPException(409, "The lead changed while the schedule was starting")

        def bind(turn):
            if not scheduled:
                return turn

            def begin(conn, run_id):
                scheduled(conn, run_id)
                turn.begin(conn, run_id)
            return turn._replace(begin=begin)

        if leading:
            mode = "chat"
            _refuse_limits(body, "A lead chat")
            if _turned_off(body):
                raise HTTPException(422, "A lead chat hands work to threads that can change files and read the web, so it "
                                         "cannot take a message with those turned off. Use a regular chat for that")
        if leading and lead["leader"] != lead_work.HORIZON:
            if scheduled:
                await check_usage(lead["leader"])
            else:
                try:
                    # The page's model is not the lead's here. It is what the lead's Horizon threads use.
                    ledger.set_conversation_model(conversation_id, await choose_model(conversation_id, provider_id, model))
                except (HTTPException, ProviderError, ValueError):
                    pass  # Horizon has no usable model. The lead can still start the outside programs' threads.
            try:
                run = leads.turn(lead, content, bind(leads.lead_turn(conversation_id, owner=not scheduled)), **({
                    "request_id": request_id, "request_fingerprint": request_fingerprint, "expected_run_id": expected_run_id}
                    if request_id else {}))
            except RunBusyError:
                raise HTTPException(409, "A run is already active for this conversation") from None
            except ProviderError as exc:
                raise HTTPException(503, str(exc)) from None
            except (ValueError, OSError) as exc:
                raise HTTPException(422, str(exc)) from None
            store.set_conversation_title_if_default(conversation_id, content.strip().splitlines()[0][:80])
            return {"run": run}
        turn = None
        try:
            if getattr(runtime, "ledger", None):
                if members:
                    profiles = [ade_api.load_agent(store, name) for name in members]
                    if any(profile is None for profile in profiles):
                        missing = [name for name, profile in zip(members, profiles) if profile is None]
                        raise ValueError(f"Saved agent profile no longer exists: {missing[0]}")
                    if len(members) == 1:
                        if body.get("agent", members[0]) != members[0]:
                            raise ValueError("This conversation is bound to its saved agent profile")
                        config = ade_api.run_config({**body, "agent": members[0], "mode": mode}, store)
                        config["bound_agent"] = members[0]
                    else:
                        if "agent" in body:
                            raise ValueError("This conversation is bound to its saved agent profiles")
                        config = ade_api.run_config({**{key: value for key, value in body.items() if key != "agent"}, "mode": mode}, store)
                        config["agent_profiles"] = [
                            {"name": name, "config": profile} for name, profile in zip(members, profiles)]
                        config["allow_writes"] = False
                else:
                    config = ade_api.run_config({**body, "mode": mode}, store)
                if leading:
                    turn = bind(leads.lead_turn(conversation_id, owner=not scheduled))
                    config = {**config, **turn.config}
                task_id = _valid_id(body.get("task_id")) if mode == "coding" else None
                coding_task = workspaces.task(task_id) if mode == "coding" else None
                if mode == "coding" and coding_task is None:
                    raise ValueError("Coding workspace not found")
                if coding_task is not None and coding_task["status"] != "open":
                    raise ValueError(f"Coding workspace is {coding_task['status']}; start a new task")
                thread_choice = ledger.conversation_model(conversation_id)
                workspace_choice = store.preferred_model()
                selected_provider = ((config.get("provider") or provider_id) if members else
                                     (provider_id or config.get("provider"))
                                     or thread_choice.get("provider") or workspace_choice.get("provider"))
                selected_model = ((config.get("model") or None) if members else
                                  (model or (config.get("model") if provider_id is None
                                             or config.get("provider") == selected_provider else None)))
                if len(members) > 1:
                    needs_fallback = any(not profile.get("provider") for profile in profiles)
                    if needs_fallback:
                        fallback_provider = provider_id or config.get("provider") or workspace_choice.get("provider")
                        if not fallback_provider and registry:
                            fallback_provider = registry.get_profile().get("id")
                        fallback_model = model if model and provider_id in (None, fallback_provider) else None
                        if not fallback_model and config.get("provider") == fallback_provider:
                            fallback_model = config.get("model")
                        if not fallback_model:
                            fallback_model = (workspace_choice.get("model")
                                              if workspace_choice.get("provider") == fallback_provider else None)
                        config["member_fallback"] = {"provider": fallback_provider, "model": fallback_model}
                    # Group members keep their own provider/model. Pick an explicitly
                    # configured member for run-level planning so an unrelated global
                    # default cannot block the saved group.
                    planning_profile = next((profile for profile in profiles if profile.get("provider")), None)
                    if planning_profile:
                        selected_provider = planning_profile["provider"]
                        selected_model = planning_profile.get("model") or next(
                            (choice["model"] for choice in (thread_choice, workspace_choice)
                             if choice.get("provider") == selected_provider and choice.get("model")), None)
                if not selected_model and (not config.get("provider") or config["provider"] == selected_provider):
                    selected_model = config.get("model")
                if not selected_model:
                    selected_model = next((choice["model"] for choice in (thread_choice, workspace_choice)
                                           if choice.get("provider") == selected_provider and choice.get("model")), None)
                if check_usage:
                    await check_usage(selected_provider or registry.get_profile()["id"])
                if codex is not None and (selected_provider or registry.get_profile()["id"]) == "codex":
                    profile = await codex.describe()
                    if not profile["configured"]:
                        if profile.get("connection") == "unavailable":
                            raise ProviderDown(422, profile["detail"])
                        raise ValueError(profile["detail"])
                    selected_model = selected_model or profile["model"] or codex.model
                request_options = {}
                if request_id:
                    request_options = {"request_id": request_id, "request_fingerprint": request_fingerprint,
                                       "expected_run_id": expected_run_id}
                if parent_id:
                    request_options["parent_id"] = parent_id
                if turn:
                    request_options["within"] = turn.begin
                elif scheduled:
                    request_options["within"] = scheduled
                result = runtime.start(conversation_id, content, model=selected_model, mode=mode,
                                       provider_id=selected_provider, config=config, task_id=task_id,
                                       **request_options, **search_options)
            else:
                if search_options:
                    raise ValueError("Past-chat search is unavailable in this runtime")
                request_options = {"request_id": request_id} if request_id else {}
                result = runtime.start(conversation_id, content, model=model, mode=mode,
                                       provider_id=provider_id, **request_options)
            if hasattr(result, "__await__"):
                result = await result
        except RunBusyError:
            raise HTTPException(409, "A run is already active for this conversation") from None
        except ProviderError as exc:
            raise HTTPException(503, str(exc)) from None
        except (ValueError, KeyError) as exc:
            raise HTTPException(422, str(exc) or "Invalid run request") from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Could not start run") from None
        store.set_conversation_title_if_default(conversation_id, content.strip().splitlines()[0][:80])
        run = result.get("run") if isinstance(result, dict) and "run" in result else result
        if not isinstance(run, dict) or not run.get("id"):
            candidates = store.runs(conversation_id)
            run = candidates[-1] if candidates else None
        if run is None:
            raise HTTPException(500, "Runtime did not create a run")
        return {"run": run}

    @app.get("/api/runs/{run_id}/events")
    async def run_events(run_id: str, request: Request, after: int = 0):
        run_id = _valid_id(run_id)
        last = request.headers.get("last-event-id")
        try:
            cursor = int(last) if last is not None else int(after)
            if cursor < 0:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Invalid event cursor") from None
        if store.get_run(run_id) is None:
            raise HTTPException(404, "Run not found")

        return StreamingResponse(_stream_run_events(store, request, run_id, cursor), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/runs/{run_id}/steps")
    async def get_run_steps(run_id: str):
        run_id = _valid_id(run_id)
        if store.get_run(run_id) is None:
            raise HTTPException(404, "Run not found")
        safe_fields = {"returncode", "timed_out", "error", "outcome"}
        steps = []
        for step in ledger.steps(run_id):
            if step["kind"] != "tool":
                continue
            result = step["result"] if isinstance(step["result"], dict) else {}
            steps.append({"id": step["id"], "name": step["name"], "agent": step["agent"],
                          "status": step["status"],
                          "result": {key: value for key, value in result.items() if key in safe_fields}})
        return {"steps": steps}

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str, request: Request):
        _write_guard(request)
        run_id = _valid_id(run_id)
        if store.get_run(run_id) is None:
            raise HTTPException(404, "Run not found")
        if runtime is None:
            raise HTTPException(503, "Runtime is unavailable")
        try:
            result = runtime.cancel(run_id)
            if hasattr(result, "__await__"):
                result = await result
            requested = False
            if not result and getattr(runtime, "ledger", None):
                # Another worker may own this run; it picks the request up on its next lease renewal.
                # A run that had stopped already may still have been waiting for its automatic resume.
                stopped = runtime.ledger.stop(run_id)
                requested, result = stopped == "requested", stopped == "unplanned"
                if result:
                    runtime._report_back(run_id, "cancelled")
        except Exception:
            raise HTTPException(503, "Could not cancel run") from None
        return {"cancelled": bool(result), **({"requested": True} if requested else {})}

    @app.get("/api/episodes")
    async def list_episodes(limit: int = 100, offset: int = 0):
        if limit < 1 or limit > 1000:
            raise HTTPException(422, "limit must be between 1 and 1000")
        if offset < 0 or offset > 10_000_000:
            raise HTTPException(422, "offset must be between 0 and 10000000")
        total = store.count_episodes()
        episodes = store.list_episodes(limit=limit, offset=offset)
        return json_reply({"episodes": episodes, "offset": offset, "limit": limit, "total": total})

    @app.get("/api/episodes/{episode_id}")
    async def get_episode(episode_id: str):
        episode = store.get_episode(_valid_id(episode_id))
        if episode is None:
            raise HTTPException(404, "Episode not found")
        return {"episode": episode}

    @app.get("/api/runs/{run_id}/episode")
    async def get_run_episode(run_id: str):
        run_id = _valid_id(run_id)
        if store.get_run(run_id) is None:
            raise HTTPException(404, "Run not found")
        episode = store.get_episode_for_run(run_id)
        if episode is None:
            raise HTTPException(404, "Episode not found")
        return {"episode": episode}

    @app.post("/api/runs/{run_id}/outcome")
    async def run_outcome(run_id: str, request: Request):
        _write_guard(request)
        run_id = _valid_id(run_id)
        body = await _body(request)
        outcome = body.get("outcome")
        if set(body) != {"outcome"} or not isinstance(outcome, str) or outcome not in EPISODE_OUTCOMES:
            raise HTTPException(422, 'outcome must be "succeeded" or "failed"')
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "Run not found")
        if run.get("status") not in {"completed", "complete", "succeeded"}:
            raise HTTPException(409, "Only completed runs can receive outcome feedback")
        lock = outcome_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            episode = store.get_episode_for_run(run_id)
            if episode is None:
                # Messages are conversation scoped and may contain unrelated or sensitive content.
                # Never infer a legacy run's goal/result from neighboring messages.
                raise HTTPException(409, "No run-scoped episode evidence is available for this run")
            if episode.get("outcome") not in {None, "unrated", outcome}:
                raise HTTPException(409, "Run outcome feedback was already recorded differently")
            record_outcome = getattr(runtime, "record_outcome", None)
            if callable(record_outcome):
                try:
                    result = record_outcome(run_id, outcome)
                    if hasattr(result, "__await__"):
                        result = await result
                except ValueError:
                    raise HTTPException(409, "Run outcome feedback conflicts with the recorded outcome") from None
                except Exception:
                    raise HTTPException(503, "Could not record run outcome") from None
                if not isinstance(result, dict) or "episode" not in result or "skill" not in result:
                    raise HTTPException(503, "Runtime did not return an outcome result")
                skill = result["skill"]
                rewrite = getattr(runtime, "rewrite_draft", None)
                if (skill and callable(rewrite) and result.get("draft_created", True)
                        and (skill.get("provenance") or "").startswith("deterministic")):
                    schedule_rewrite(rewrite, run_id, skill)  # the model call must not hold this request
                return {"episode": result["episode"], "skill": skill}

            try:
                atomic_update = getattr(store, "set_episode_outcome_and_record_skill_uses", None)
                if callable(atomic_update):
                    from .builtin import BUILTIN_SKILL_IDS
                    skill_ids = []
                    for event in store.events(run_id, kind="skill_used"):
                        data = event.get("data") or {}
                        used = data.get("skills", []) if isinstance(data, dict) else []
                        if isinstance(used, list):
                            skill_ids.extend(
                                item["id"] for item in used
                                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
                                and item["id"] not in BUILTIN_SKILL_IDS
                            )
                    episode = atomic_update(run_id, outcome, list(dict.fromkeys(skill_ids)))
                else:
                    episode = store.set_episode_outcome(run_id, outcome)
            except ValueError:
                raise HTTPException(409, "Run outcome feedback conflicts with the recorded outcome") from None
            draft = None
            if outcome == "succeeded":
                from .learning import propose_skill
                draft = propose_skill(store, episode)
            return {"episode": episode, "skill": draft}

    @app.get("/api/skills")
    async def list_skills(status: str | None = None):
        if status is not None and status not in SKILL_STATUSES:
            raise HTTPException(422, "Invalid skill status")
        from .builtin import BLOCKER_RECOVERY_SKILL, CLI_SKILL
        stored = store.list_skills(status=status)
        # Preserve the existing active-list contract: CLI remains first and stored skills follow it.
        return {"skills": [CLI_SKILL, *stored, BLOCKER_RECOVERY_SKILL]
                if status in (None, "active") else stored}

    @app.post("/api/skills")
    async def create_skill(request: Request):
        _write_guard(request)
        data = await _body(request)
        if data.keys() != SKILL_FIELDS.keys() or any(not isinstance(data[key], str)
                or not 1 <= len(data[key].strip()) <= maximum for key, maximum in SKILL_FIELDS.items()):
            raise HTTPException(422, "Provide a title, description and instructions for the skill draft")
        return {"skill": store.create_skill(*(data[key].strip() for key in SKILL_FIELDS))}

    @app.get("/api/skills/tests")
    def skill_tests():
        """How many tested skills wait for the owner's approval, and which skill is being tested now."""
        return {"waiting": sum(skill_test_passed(skill) for skill in store.list_skills(status="draft")),
                "testing": skill_tester.testing if skill_tester else None}

    @app.get("/api/skills/{skill_id}")
    async def get_skill(skill_id: str):
        if skill_id in {"horizon-cli", "blocker-recovery"}:
            from .builtin import BLOCKER_RECOVERY_SKILL, CLI_SKILL
            return {"skill": CLI_SKILL if skill_id == "horizon-cli" else BLOCKER_RECOVERY_SKILL}
        skill = store.get_skill(_valid_id(skill_id))
        if skill is None:
            raise HTTPException(404, "Skill not found")
        return {"skill": skill}

    @app.patch("/api/skills/{skill_id}")
    async def update_skill(skill_id: str, request: Request):
        _write_guard(request)
        skill_id = _valid_id(skill_id)
        body = await _body(request)
        if not body or set(body) - (set(SKILL_FIELDS) | {"status", "force"}):
            raise HTTPException(422, "Provide skill fields to update")
        force = body.pop("force", False)
        if type(force) is not bool or (force and body.get("status") != "active"):
            raise HTTPException(422, "force must be true and only goes with status active")
        if not body:
            raise HTTPException(422, "Provide skill fields to update")
        for field, maximum in SKILL_FIELDS.items():
            if field in body and (not isinstance(body[field], str) or not body[field].strip() or len(body[field]) > maximum):
                raise HTTPException(422, f"{field} must be non-empty text up to {maximum} characters")
        if "status" in body and (not isinstance(body["status"], str) or body["status"] not in SKILL_STATUSES):
            raise HTTPException(422, "Invalid skill status")
        existing = store.get_skill(skill_id)
        if existing is None:
            raise HTTPException(404, "Skill not found")
        if "status" in body:
            allowed = {"draft": {"draft", "active", "rejected"}, "active": {"active", "paused"}, "paused": {"paused", "active"},
                       "rejected": {"rejected", "active"}}
            if body["status"] not in allowed.get(existing.get("status"), set()):
                raise HTTPException(422, "Invalid skill status transition")
        edited = any(key in body and body[key] != existing.get(key) for key in SKILL_FIELDS)
        if body.get("status") == "active" and (existing.get("status") != "active" or edited):
            # Every way into active (draft, rejected or paused, or an edit of an active skill) needs a gate
            # record for exactly this text, unless the user deliberately forces it (recorded on the skill).
            if force:
                updated = store.force_activate_skill(skill_id, {key: body[key] for key in SKILL_FIELDS if key in body})
                if updated is None:
                    raise HTTPException(404, "Skill not found")
                return {"skill": updated}
        try:
            updated = store.update_skill(skill_id, require_gate=True, **body)
        except ValueError:
            # The gate check runs inside the write's transaction, so a concurrent edit cannot slip past it.
            raise HTTPException(409, "This skill has not passed the eval gate for its current text. Run "
                                     "`horizon skills test`, or activate it deliberately with force=true "
                                     "(`horizon skill activate ID --force`).")
        if updated is None:
            raise HTTPException(404, "Skill not found")
        return {"skill": updated}

    def memory_history(items):
        revisions = {}
        now = datetime.now(timezone.utc)
        for item in items:
            item["stale"] = False
            item["stale_reason"] = None
            item["superseded"] = bool(item.get("superseded_by"))
            if item.get("kind") != "fact":
                continue
            try:
                checked = datetime.fromisoformat((item.get("checked_at") or "").replace("Z", "+00:00"))
                expires = datetime.fromisoformat((item.get("expires_at") or "").replace("Z", "+00:00"))
                if checked.tzinfo is None or expires.tzinfo is None:
                    raise ValueError
            except ValueError:
                item["stale"], item["stale_reason"] = True, "unknown_timestamp"
                continue
            if checked > now:
                item["stale"], item["stale_reason"] = True, "checked_in_future"
            elif expires <= now:
                item["stale"], item["stale_reason"] = True, "expired"
            elif item.get("repository_id"):
                repo = item["repository_id"]
                if repo not in revisions:
                    record = next((repo_row for repo_row in workspaces.repositories() if repo_row["id"] == repo), None)
                    try:
                        revisions[repo] = git(record["path"], "rev-parse", "--verify", "HEAD").strip() if record else None
                    except (OSError, ValueError, subprocess.TimeoutExpired):
                        revisions[repo] = None
                if not item.get("repo_revision"):
                    item["stale"], item["stale_reason"] = True, "unknown_revision"
                elif revisions[repo] is None:
                    item["stale"], item["stale_reason"] = True, "dependency_unavailable"
                elif item["repo_revision"] != revisions[repo]:
                    item["stale"], item["stale_reason"] = True, "dependency_changed"
        return items

    @app.get("/api/memories")
    def memories(q: str | None = None, repository_id: str | None = None,
                 limit: int | None = Query(None, ge=1, le=1000)):
        if repository_id is not None:
            repository_id = _valid_id(repository_id)
        if q is not None:
            rows = store.search_memories(q, limit=limit or 100, repository_id=repository_id,
                                         every_scope=True, use_embeddings=False)
        else:
            rows = store.list_memories()
            if repository_id:
                rows = [row for row in rows if row["scope"] == "user" or
                        (row["scope"] == "project" and row.get("repository_id") == repository_id)]
            if limit is not None:
                rows = rows[-limit:]
        return json_reply({"memories": memory_history(rows)})

    @app.post("/api/memories")
    @app.patch("/api/memories/{memory_id}")
    async def historical_memory_is_read_only(request: Request):
        _write_guard(request)
        raise HTTPException(410, "SQLite memory is read-only; edit MEMORY.md or USER.md instead")

    @app.delete("/api/memories/{memory_id}")
    def forget_memory(memory_id: str, request: Request):
        """Stop using a memory Horizon saved by itself. It stays in the history as forgotten."""
        _write_guard(request)
        if not store.forget_memory(_valid_id(memory_id)):
            raise HTTPException(410, "Only a memory that Horizon saved by itself, and still uses, can be forgotten. "
                                     "Edit MEMORY.md or USER.md instead.")
        return {"forgotten": memory_id}

    @app.get("/api/memory/documents/{name}")
    def get_memory_document(name: str):
        if name not in DOCUMENTS or store.owner_root is None:
            raise HTTPException(404, "Unknown owner memory document")
        return {"name": name, "content": read_owner_document(store.owner_root, name), "max_chars": DOCUMENT_LIMIT}

    owner_memory_lock = asyncio.Lock()

    @app.put("/api/memory/documents/{name}")
    async def put_memory_document(name: str, request: Request):
        _write_guard(request)
        if name not in DOCUMENTS or store.owner_root is None:
            raise HTTPException(404, "Unknown owner memory document")
        payload = await _body(request)
        if payload.keys() != {"content"}:
            raise HTTPException(422, "Only content can be edited")
        async with owner_memory_lock:
            try:
                await asyncio.to_thread(write_owner_document, store.owner_root, name, payload["content"])
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            except OSError:
                raise HTTPException(503, "Could not save owner memory document") from None
            return await asyncio.to_thread(get_memory_document, name)

    @app.get("/api/suggestions")
    def list_suggestions(status: str | None = Query(None, pattern="^(pending|accepted|dismissed)$"),
                         limit: int = Query(100, ge=1, le=500)):
        return {"suggestions": store.suggestions(status, limit)}

    def append_owner_memory(text: str) -> None:
        root = store.owner_root
        if root is None:
            raise HTTPException(409, "MEMORY.md is unavailable for this store")
        line = "- " + " ".join(text.split())
        try:
            current = read_owner_document_to_change(root, "MEMORY.md")
        except ValueError:
            raise HTTPException(409, f"MEMORY.md is longer than {DOCUMENT_LIMIT} characters or cannot be read as text; "
                                     "fix it first, then accept again") from None
        if line in current.splitlines():
            return  # An interrupted write may already have added the line; retry without duplicating it.
        updated = (current.rstrip("\n") + "\n" if current.strip() else "") + line + "\n"
        if len(updated) > DOCUMENT_LIMIT:
            raise HTTPException(409, f"MEMORY.md would exceed {DOCUMENT_LIMIT} characters; trim it first, then accept again")
        try:
            write_owner_document(root, "MEMORY.md", updated)
        except (ValueError, OSError):
            raise HTTPException(503, "Could not save MEMORY.md") from None

    @app.post("/api/suggestions/{suggestion_id}/{decision}")
    async def decide_suggestion(suggestion_id: str, decision: str, request: Request):
        """Accepting a MEMORY.md suggestion appends its line to MEMORY.md; accepting an improvement only
        records that the owner saw it. "start" accepts an improvement and makes it a goal. Nothing is ever applied
        without this call."""
        _write_guard(request)
        if decision not in {"accept", "dismiss"} and not (decision == "start" and goals):
            raise HTTPException(404, "Unknown decision")
        suggestion_id = _valid_id(suggestion_id)
        choice = await choose_model(None, None, None) if decision == "start" else None
        async with owner_memory_lock:
            item = await asyncio.to_thread(store.suggestion, suggestion_id)
            if item is None:
                raise HTTPException(404, "Suggestion not found")
            if item["status"] != "pending":
                raise HTTPException(409, f"Suggestion is already {item['status']}")
            if choice and item["kind"] != "improvement":
                raise HTTPException(422, "Only an improvement can become a goal")
            try:
                decided = await asyncio.to_thread(store.decide_suggestion, suggestion_id,
                                                  "dismissed" if decision == "dismiss" else "accepted",
                                                  append_memory=append_owner_memory)
            except MemoryPromotionUnavailable:
                raise HTTPException(409, "This suggestion is no longer current or is not eligible for MEMORY.md; dismiss it") from None
            if decided is None:
                raise HTTPException(409, "Suggestion was decided meanwhile")
        if not choice:
            return {"suggestion": decided}
        goal = await asyncio.to_thread(goals.create, goal_work.suggested_goal(item["text"]), choice["provider"], choice["model"])
        goal_driver.wake()
        return {"suggestion": decided, "goal": goals.describe(goal)}

    @app.get("/api/files")
    async def list_files(path: str = "."):
        result = await toolbox.execute("list_files", {"path": path})
        if "error" in result:
            raise HTTPException(400, result["error"])
        return {"files": result["entries"]}

    @app.get("/api/files/content")
    async def file_content(path: str):
        result = await toolbox.execute("read_file", {"path": path})
        if "error" in result:
            raise HTTPException(400, result["error"])
        return result

    ade_api.install(app, store, ledger, workspaces, runtime, _write_guard, _body, _valid_id,
                    monitor=monitor)
    if schedules:
        async def scheduled_run(conversation_id, content, attach, check_usage, leader):
            return await submit_run(conversation_id, {"content": content}, scheduled=attach, check_usage=check_usage,
                                    expected_leader=leader)

        schedules.submit_run = scheduled_run
        app.state.schedules = schedules
        install_schedules(app, schedules, _write_guard, _body, _valid_id)
    if goals:
        submit_goal = goal_work.install(app, goals, goal_driver, runtime, workspaces, _write_guard, _body, _valid_id, choose_model)
        if schedules:
            async def scheduled_goal(conversation_id, content, attach, check_usage):
                return await submit_goal({"conversation_id": conversation_id, "text": content},
                                         scheduled=attach, check_usage=check_usage)
            schedules.submit_goal = scheduled_goal
    if leads:
        lead_work.install(app, leads, _write_guard, _body, _valid_id, choose_model)
    if room:
        teamchat.install(app, room, _write_guard, _body, _valid_id)
    web_dir = SOURCE_WEB if (SOURCE_WEB / "index.html").is_file() else Path(sys.prefix) / "share" / "horizon" / "web"
    if web_dir.is_dir():
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")
    return app
