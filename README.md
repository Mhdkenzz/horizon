# Horizon

A model-independent agent workspace: one main chat to do work, and an Agent Room for several perspectives on the same request.

## Run

The existing project environment contains the required Python packages. No model downloads or new packages are needed for this checkout.

```bash
cd /media/kenz/data/projects/horizon
.venv/bin/python -m horizon
```

Open <http://127.0.0.1:8787>. The default model is the already available `qwen3:4b-instruct` served by Ollama at `http://127.0.0.1:11434`.

This first release uses FastAPI, a small explicit agent loop, SQLite FTS, and a buildless browser UI. React/Vite, LangGraph, LiteLLM, and PostgreSQL/pgvector are proposed upgrades, pending dependency approval. Provider adapters, storage, tools, and the UI are separate modules so those upgrades do not require changing the product's data flow.

## Data and execution

- New conversations, messages, events, runs, and memory use `.horizon/dev-v1.sqlite3`.
- Agent file access defaults to `.horizon/workspace/`. Set `HORIZON_WORKSPACE` to use another directory.
- Pre-existing `.horizon/horizon.sqlite3`, credentials, skills, and memories are preserved.
- File tools reject paths outside the workspace and private paths such as `.env`, `.git`, and `.horizon`.
- Terminal tools are disabled by default. `HORIZON_ALLOW_TERMINAL=1` enables trusted command execution on this machine. It is not an operating-system sandbox.
- Keep this single-user development server on loopback. Public/cloud hosting needs authentication, per-user storage, and sandboxed workers first.

## Models

Set provider configuration in the server's environment before launching. Provider secrets stay on the server. The browser receives model names and connection status.

```bash
# Existing local Ollama server
export HORIZON_PROVIDER=ollama
export OLLAMA_ENDPOINT=http://127.0.0.1:11434
export OLLAMA_MODEL=qwen3:4b-instruct
```

For a cloud provider that exposes the OpenAI chat-completions protocol, set `HORIZON_PROVIDER=openai`, `OPENAI_BASE_URL` (including `/v1` when required), `OPENAI_MODEL`, and `OPENAI_API_KEY` in your environment. Use actual API model identifiers from your provider. Cloudroom agent display names are not necessarily public API model identifiers.

`OPENAI_COMPATIBLE_ENDPOINT` and `OPENAI_COMPATIBLE_MODEL` override the corresponding base URL and model variables. OpenAI-compatible local servers can use their existing endpoint without downloading another model.

For APIs that require `max_completion_tokens`, set `OPENAI_TOKEN_FIELD=max_completion_tokens`. `OPENAI_MAX_TOKENS` controls the cloud output budget (default 1024, capped at 8192). The initial harness uses conservative context and tool budgets for small-model testing; these are application limits, separate from a model's advertised maximum context.

## Memory

Full conversation history is preserved separately from the bounded context sent to a model. Durable facts can be inspected, edited, or deleted in the Memory panel. Retrieved facts carry their scope, source, and timestamps. The initial store uses full-text retrieval; semantic/vector retrieval is a follow-up, not a claimed feature of this release.

## Verify

```bash
.venv/bin/python -m pytest
```

Tests use temporary workspaces/databases and fake providers. Real-model smoke testing is separate so routine tests do not require a running model server or spend cloud credits.

## Architecture

```text
Browser UI
    → FastAPI + SSE
        → Agent runtime
            → Provider adapters → local or cloud models
            → Workspace tools
            → Conversation/run/event/memory store
```

Run activity is persisted and can be replayed when the browser reconnects. Interrupted runs are reported honestly; automatic process-level continuation of an interrupted tool call is not implemented.

See [BUILD_PLAN.md](BUILD_PLAN.md) for module contracts and scope.

## Horizon CLI

The CLI uses the same loopback FastAPI service as the browser. Run it from a checkout with `.venv/bin/python -m horizon`; installed environments also provide `horizon`.

```bash
horizon thread create "Release review"
horizon send "Summarize the remaining risks" --wait
horizon room create "Design alternatives"
horizon room send "Compare two approaches" --wait
horizon run show RUN_ID
horizon run artifact RUN_ID STEP_ID
horizon skill show horizon-cli
```

Run `horizon --help` and each command's `--help` for the full interface. Thread selection, profiles, model defaults, skills, memory, and runs are shared with the browser. `--wait` streams event records and exits nonzero on a failed, interrupted, incomplete, or cancelled run.

## Coding tasks

From the browser, open **Workspace → Tasks**, add or select a local Git repository, enter a verification command as a JSON array of arguments, then send the task in the composer. In the CLI:

```bash
horizon repo add /path/to/repository
horizon code start REPO_ID "Fix the rounding error and keep the current API" \
  --criteria "The existing rounding tests pass" \
  --verify '["python3","-m","unittest"]' --wait
horizon code review TASK_ID
horizon code accept TASK_ID --digest REVIEW_DIGEST
```

A coding workspace starts from the source repository's committed `HEAD`. Horizon edits the isolated worktree, shows the exact diff, and links observed tool steps to the acceptance checklist. Run verification requires Linux with Bubblewrap and working user namespaces. The approved command receives a restricted environment, a read-only worktree, and no network access. Commands needing dependencies outside the system mounts or writing into the checkout need a different setup.

Acceptance records the reviewed snapshot on a dedicated Git branch. Discard removes the task worktree. An interrupted run can resume from recorded evidence when the outcome of every prior mutation is known. An uncertain change requires manual inspection.

Set `--budgets '{"tool_calls":24,"model_turns":30,"seconds":360,"context_chars":24000,"verification_seconds":60}'` to override limits. Store a default profile with `horizon agent set NAME` or a workspace model default with `horizon model select PROVIDER MODEL`. Pass `--read-only` for an inspection run. The browser distinguishes a completed response from a user-confirmed task outcome. Coding runs require linked passing evidence for every criterion to complete.

See [the ADE development board](docs/ADE_BOARD.md) for verification results and remaining work.
