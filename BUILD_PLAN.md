# Horizon MVP

Horizon is a model-independent agent workspace. Cloud and local providers are equal peers.

## First release

- Main chat with persisted conversations and streamed run activity.
- Bounded agent loop with typed tool calls, context budgets, cancellation, and visible failures.
- Workspace-scoped file operations. Terminal execution is off by default and requires explicit enablement; this is a trusted single-user development server, not an internet-facing sandbox.
- Agent Room: three agents discuss a user request concurrently with separate working contexts; their messages remain visible and persisted.
- Memory: user/project facts with source, timestamps, editing/deletion, and retrieval. Preserve full history separately from selected context. SQLite FTS initially for a runnable base; PostgreSQL/pgvector is the production storage target.
- Provider settings for OpenAI-compatible cloud endpoints and Ollama. Secrets come from environment variables and never from responses or browser storage.

## File ownership for execution

- Storage/tools executor: `horizon/store.py`, `horizon/tools.py`, `tests/test_store.py`, `tests/test_tools.py` only.
- Harness/API executor (next): `horizon/providers.py`, `horizon/runtime.py`, `horizon/api.py`, `horizon/__init__.py`, integration tests.
- UI executor (next): `web/` only.
- Parent: integration contracts, launch documentation, packaging, final checks.

Use `.horizon/dev-v1.sqlite3` for the new application. Do not read or change the pre-existing database, auth, skills, memories, or USER.md under `.horizon/`.

## Storage contract

`Store(path)` with `create_conversation(title="New conversation", mode="chat")`, `list_conversations()`, `get_conversation(id)`, `add_message(conversation_id, role, content, agent=None)`, `messages(conversation_id)`, `create_run(conversation_id, model, mode="chat")`, `update_run(id, status, error=None)`, `runs(conversation_id)`, `add_event(run_id, kind, data)`, `events(run_id, after=0)`, `add_memory(content, scope="project", source="user")`, `list_memories()`, `search_memories(query, limit=5)`, `update_memory(id, content)`, `delete_memory(id)`.

Return JSON-compatible dictionaries, IDs as UUID strings, timestamps as UTC strings. Event IDs must increase so SSE can reconnect. Use transactions, foreign keys, and thread-safe per-operation connections. Return None for missing records.

## Tools contract

`Toolbox(workspace, allow_terminal=False)`; `schemas()` returns OpenAI tool definitions; `execute(name, arguments)` is async and returns a JSON-compatible result. Tools: `list_files(path=".")`, `read_file(path)`, `write_file(path, content)`, `run_command(argv)` (only advertised/enabled when allowed). Limit output and time; no shell, no path traversal/symlink escape, no access to .env/.git/.horizon/private files. Write only beneath selected workspace. Terminal is a trusted local opt-in, not a sandbox. Tests use temporary workspaces, never the user's project files.

## Quality gates

- GPT-6 Luna implements; GPT-6.1 Sol reviews independently.
- Tests use temporary databases/workspaces and deterministic provider doubles.
- Real inference smoke tests use the smallest available local generation model (currently Qwen 4B candidates); no downloads or extra model installs.
- Browser QA for chat, provider selection, conversation reload, memory CRUD, Agent Room, cancellation, and failure states.
