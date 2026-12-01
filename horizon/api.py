"""Loopback HTTP API for the Horizon local workspace."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import ade_api
from .coding import Workspaces
from .ledger import Ledger
from .store import Store
from .tools import Toolbox

MAX_JSON_BYTES = 1_000_000
MAX_TEXT_CHARS = 100_000
VALID_MODES = {"chat", "agent_room", "coding"}
EPISODE_OUTCOMES = {"succeeded", "failed"}
SKILL_STATUSES = {"draft", "active", "paused"}
SKILL_FIELDS = {"title": 200, "description": 2000, "instructions": 20_000}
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


def _valid_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(400, "Invalid id") from None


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
    try:
        result = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid JSON") from None
    if not isinstance(result, dict):
        raise HTTPException(400, "JSON body must be an object")
    return result


def _write_guard(request: Request) -> None:
    host_value = request.headers.get("host", "")
    if host_value.startswith("[") and "]" in host_value:
        host_header = host_value[1:host_value.index("]")]
    else:
        host_header = host_value.rsplit(":", 1)[0] if host_value.count(":") == 1 else host_value
    if not _is_loopback(host_header):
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


async def _stream_run_events(store: Store, request: Request, run_id: str, cursor: int):
    while True:
        for event in store.events(run_id, after=cursor):
            cursor = event["id"]
            payload = json.dumps({"id": event["id"], "kind": event["kind"], "data": event["data"]}, ensure_ascii=False)
            yield f"id: {event['id']}\nevent: message\ndata: {payload}\n\n"

        current = store.get_run(run_id)
        if current is None or current["status"] != "running":
            # The run may have become terminal while a prior event was being
            # yielded. Fetch once more so terminal events appended in that
            # interval are not lost when the stream closes.
            for event in store.events(run_id, after=cursor):
                cursor = event["id"]
                payload = json.dumps({"id": event["id"], "kind": event["kind"], "data": event["data"]}, ensure_ascii=False)
                yield f"id: {event['id']}\nevent: message\ndata: {payload}\n\n"
            break
        if await request.is_disconnected():
            break
        await asyncio.sleep(0.1)


def create_app(db_path: str | Path | None = None, workspace: str | Path | None = None,
               registry: Any = None, runtime: Any = None) -> FastAPI:
    data = state_root()
    database = Path(db_path) if db_path is not None else Path(os.environ.get("HORIZON_DB", data / "dev-v1.sqlite3"))
    workdir = Path(workspace) if workspace is not None else Path(os.environ.get("HORIZON_WORKSPACE", data / "workspace"))
    terminal = os.environ.get("HORIZON_ALLOW_TERMINAL", "").strip().lower() in {"1", "true", "yes", "on"}
    store = Store(database)
    ledger = Ledger(store)
    workspaces = Workspaces(store, database.resolve().parent / "worktrees")
    workdir.mkdir(parents=True, exist_ok=True)
    toolbox = Toolbox(workdir, allow_terminal=terminal)
    if registry is None:
        try:
            from .providers import ProviderRegistry
            registry = ProviderRegistry()
        except ImportError:
            registry = None
    if runtime is None and registry is not None:
        runtime = _runtime_instance(store, toolbox, registry, workspaces)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ledger.recover()
        yield
        if runtime is not None:
            tasks = list(getattr(runtime, "tasks", {}).values())
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="Horizon", lifespan=lifespan)
    app.state.store, app.state.toolbox = store, toolbox
    app.state.registry, app.state.runtime = registry, runtime
    app.state.ledger, app.state.workspaces = ledger, workspaces
    app.state.workspace = workdir.resolve()
    app.state.terminal_enabled = terminal
    outcome_locks: dict[str, asyncio.Lock] = {}

    @app.middleware("http")
    async def loopback_host_guard(request: Request, call_next):
        host_value = request.headers.get("host", "")
        if host_value.startswith("[") and "]" in host_value:
            hostname = host_value[1:host_value.index("]")]
        else:
            hostname = host_value.rsplit(":", 1)[0] if host_value.count(":") == 1 else host_value
        if not _is_loopback(hostname):
            return JSONResponse({"detail": "Host must be loopback"}, status_code=400)
        return await call_next(request)

    @app.get("/api/config")
    async def config():
        providers = []
        default_provider = "ollama"
        preferred = _preferred_model(store)
        if registry is not None:
            try:
                default_profile = registry.get_profile()
                if isinstance(default_profile, dict) and default_profile.get("id") in {"ollama", "openai"}:
                    default_provider = default_profile["id"]
            except Exception:
                pass
        for provider_id, label in (("ollama", "Ollama"), ("openai", "OpenAI compatible")):
            profile = {}
            if registry is not None:
                try:
                    profile = registry.get_profile(provider_id)
                    models = await registry.discover_models(provider_id)
                except Exception:
                    profile, models = {}, []
            else:
                models = []
            default_model = profile.get("model", "")
            if preferred.get("provider") == provider_id and profile.get("configured"):
                default_provider = provider_id
                default_model = preferred["model"]
            if default_model and default_model not in models:
                models = [default_model, *models]
            providers.append({"id": provider_id, "label": label, "models": models,
                              "default_model": default_model, "configured": bool(profile.get("configured", False))})
        return {"providers": providers, "default_provider": default_provider, "workspace": str(app.state.workspace), "terminal_enabled": terminal}

    @app.put("/api/models/default")
    async def set_default_model(request: Request):
        _write_guard(request)
        data = await _body(request)
        provider_id, model = data.get("provider"), data.get("model")
        if provider_id not in ("ollama", "openai") or not isinstance(model, str) or not 1 <= len(model.strip()) <= 300:
            raise HTTPException(422, "Provide a supported provider and model ID")
        try:
            if registry is None or not registry.get_profile(provider_id).get("configured"):
                raise ValueError
        except (AttributeError, ValueError):
            raise HTTPException(422, "Provider is unavailable") from None
        data = {"provider": provider_id, "model": model.strip()}
        store._transaction(lambda conn: conn.execute(
            "INSERT INTO app_preferences VALUES ('model',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(data),)))
        return data

    @app.get("/api/conversations")
    async def list_conversations(include_archived: bool = False):
        with store._connection() as conn:
            archived = {row["conversation_id"] for row in conn.execute("SELECT * FROM archived_conversations")}
        items = store.list_conversations()
        return {"conversations": [{**item, "archived": item["id"] in archived} for item in items
                                  if include_archived or item["id"] not in archived]}

    @app.post("/api/conversations")
    async def create_conversation(request: Request):
        _write_guard(request)
        body = await _body(request)
        title, mode = body.get("title", "New conversation"), body.get("mode", "chat")
        if not isinstance(title, str) or len(title) > 300:
            raise HTTPException(422, "title must be a string up to 300 characters")
        if not isinstance(mode, str):
            raise HTTPException(422, "Invalid mode")
        mode = "agent_room" if mode == "room" else mode
        if mode not in VALID_MODES:
            raise HTTPException(422, "Invalid mode")
        return {"conversation": store.create_conversation(title, mode)}

    @app.get("/api/conversations/{conversation_id}")
    async def conversation(conversation_id: str):
        conversation_id = _valid_id(conversation_id)
        item = store.get_conversation(conversation_id)
        if item is None:
            raise HTTPException(404, "Conversation not found")
        return {"conversation": item, "messages": store.messages(conversation_id), "runs": store.runs(conversation_id)}

    @app.post("/api/conversations/{conversation_id}/runs")
    async def start_run(conversation_id: str, request: Request):
        _write_guard(request)
        conversation_id = _valid_id(conversation_id)
        if store.get_conversation(conversation_id) is None:
            raise HTTPException(404, "Conversation not found")
        body = await _body(request)
        content = body.get("content")
        provider_id, model = body.get("provider"), body.get("model")
        mode = body.get("mode", store.get_conversation(conversation_id)["mode"])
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
        try:
            if getattr(runtime, "ledger", None):
                config = ade_api.run_config(body, store)
                task_id = _valid_id(body.get("task_id")) if mode == "coding" else None
                if mode == "coding" and workspaces.task(task_id) is None:
                    raise ValueError("Coding workspace not found")
                preferred = _preferred_model(store)
                selected_provider = provider_id or config.get("provider") or preferred.get("provider")
                selected_model = model or config.get("model")
                if not selected_model and selected_provider == preferred.get("provider"):
                    selected_model = preferred.get("model")
                result = runtime.start(conversation_id, content, model=selected_model, mode=mode,
                                       provider_id=selected_provider, config=config, task_id=task_id)
            else:
                result = runtime.start(conversation_id, content, model=model, mode=mode, provider_id=provider_id)
            if hasattr(result, "__await__"):
                result = await result
        except RuntimeError:
            raise HTTPException(409, "A run is already active for this conversation") from None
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
        except Exception:
            raise HTTPException(503, "Could not cancel run") from None
        return {"cancelled": bool(result)}

    @app.get("/api/episodes")
    async def list_episodes(limit: int = 100, offset: int = 0):
        if limit < 1 or limit > 1000:
            raise HTTPException(422, "limit must be between 1 and 1000")
        if offset < 0 or offset > 10_000_000:
            raise HTTPException(422, "offset must be between 0 and 10000000")
        total = store.count_episodes()
        episodes = store.list_episodes(limit=limit, offset=offset)
        return {"episodes": episodes, "offset": offset, "limit": limit, "total": total}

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
                return {"episode": result["episode"], "skill": result["skill"]}

            try:
                atomic_update = getattr(store, "set_episode_outcome_and_record_skill_uses", None)
                if callable(atomic_update):
                    skill_ids = []
                    for event in store.events(run_id):
                        if event.get("kind") != "skill_used":
                            continue
                        data = event.get("data") or {}
                        used = data.get("skills", []) if isinstance(data, dict) else []
                        if isinstance(used, list):
                            skill_ids.extend(
                                item["id"] for item in used
                                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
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
        from .builtin import CLI_SKILL
        builtins = [CLI_SKILL] if status in (None, "active") else []
        return {"skills": [*builtins, *store.list_skills(status=status)]}

    @app.post("/api/skills")
    async def create_skill(request: Request):
        _write_guard(request)
        data = await _body(request)
        if data.keys() != SKILL_FIELDS.keys() or any(not isinstance(data[key], str)
                or not 1 <= len(data[key].strip()) <= maximum for key, maximum in SKILL_FIELDS.items()):
            raise HTTPException(422, "Provide a title, description and instructions for the skill draft")
        return {"skill": store.create_skill(*(data[key].strip() for key in SKILL_FIELDS))}

    @app.get("/api/skills/{skill_id}")
    async def get_skill(skill_id: str):
        if skill_id == "horizon-cli":
            from .builtin import CLI_SKILL
            return {"skill": CLI_SKILL}
        skill = store.get_skill(_valid_id(skill_id))
        if skill is None:
            raise HTTPException(404, "Skill not found")
        return {"skill": skill}

    @app.patch("/api/skills/{skill_id}")
    async def update_skill(skill_id: str, request: Request):
        _write_guard(request)
        skill_id = _valid_id(skill_id)
        body = await _body(request)
        if not body or set(body) - (set(SKILL_FIELDS) | {"status"}):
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
            allowed = {"draft": {"draft", "active"}, "active": {"active", "paused"}, "paused": {"paused", "active"}}
            if body["status"] not in allowed.get(existing.get("status"), set()):
                raise HTTPException(422, "Invalid skill status transition")
        updated = store.update_skill(skill_id, **body)
        if updated is None:
            raise HTTPException(404, "Skill not found")
        return {"skill": updated}

    @app.get("/api/memories")
    async def memories():
        return {"memories": store.list_memories()}

    @app.post("/api/memories")
    async def add_memory(request: Request):
        _write_guard(request)
        body = await _body(request)
        content, scope = body.get("content"), body.get("scope", "project")
        repository_id = body.get("repository_id")
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_TEXT_CHARS:
            raise HTTPException(422, "content must be non-empty and at most 100000 characters")
        if not isinstance(scope, str) or scope not in {"user", "project"}:
            raise HTTPException(422, "Invalid scope")
        if repository_id is not None:
            repository_id = _valid_id(repository_id)
            if scope != "project" or not any(repo["id"] == repository_id for repo in workspaces.repositories()):
                raise HTTPException(422, "Choose a registered repository for project memory")
        return {"memory": store.add_memory(content, scope=scope, source="user", repository_id=repository_id)}

    @app.patch("/api/memories/{memory_id}")
    async def update_memory(memory_id: str, request: Request):
        _write_guard(request)
        memory_id = _valid_id(memory_id)
        body = await _body(request)
        content = body.get("content")
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_TEXT_CHARS:
            raise HTTPException(422, "content must be non-empty and at most 100000 characters")
        item = store.update_memory(memory_id, content)
        if item is None:
            raise HTTPException(404, "Memory not found")
        return {"memory": item}

    @app.delete("/api/memories/{memory_id}")
    async def delete_memory(memory_id: str, request: Request):
        _write_guard(request)
        memory_id = _valid_id(memory_id)
        if not store.delete_memory(memory_id):
            raise HTTPException(404, "Memory not found")
        return {"deleted": True}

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

    ade_api.install(app, store, ledger, workspaces, runtime, _write_guard, _body, _valid_id)
    web_dir = SOURCE_WEB if (SOURCE_WEB / "index.html").is_file() else Path(sys.prefix) / "share" / "horizon" / "web"
    if web_dir.is_dir():
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")
    return app


def _preferred_model(store):
    with store._connection() as conn:
        row = conn.execute("SELECT value FROM app_preferences WHERE key='model'").fetchone()
    return json.loads(row["value"]) if row else {}
