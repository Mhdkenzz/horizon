# Horizon

A model-independent agent workspace: one main chat to do work, and an Agent Room for several perspectives on the same request.

## Run

Install the project dependencies once. No model downloads are required.

```bash
cd horizon
uv pip install --python .venv/bin/python -e .
.venv/bin/python -m playwright install chromium
.venv/bin/python -m horizon
```

Open <http://127.0.0.1:8787>. The default model is the already available `qwen3:4b-instruct` served by Ollama at `http://127.0.0.1:11434`.

This first release uses FastAPI, a small explicit agent loop, SQLite FTS, and a buildless browser UI. React/Vite, LangGraph, LiteLLM, and PostgreSQL/pgvector are proposed upgrades, pending dependency approval. Provider adapters, storage, tools, and the UI are separate modules so those upgrades do not require changing the product's data flow.

## Data and execution

- Conversations, messages, events, runs and verification records use `.horizon/dev-v1.sqlite3`.
- Agent file access defaults to `.horizon/workspace/`. Set `HORIZON_WORKSPACE` to use another directory.
- Pre-existing `.horizon/horizon.sqlite3`, credentials, skills, and memories are preserved.
- File tools reject paths outside the workspace and private paths such as `.env`, `.git`, and `.horizon`.
- Terminal tools are disabled by default. `HORIZON_ALLOW_TERMINAL=1` enables trusted command execution on this machine. It is not an operating-system sandbox.
- `browser_search` and `browser_open` use a local headless Chromium browser. They only access public HTTP(S) addresses and treat page content as untrusted reference material. Search results come from Brave Search; normal website rate limits still apply.
- Keep this single-user development server on loopback. Public/cloud hosting needs authentication, per-user storage, and sandboxed workers first.

### Deciding instead of asking

Horizon does what you ask with the tools it has and says what it chose. It asks first only when an action cannot be undone, reaches outside the workspace, or needs something only you know.

- A writable chat whose reply only asks for a go-ahead or a detail, such as "Would you like me to…?", is sent back once to do the work. If it still asks, you get the question, and the run records an `owner_question` event. This costs one extra model call. Read-only runs, rooms and saved-agent groups are never sent back.
- A chat starts with the same limits as a coding run: 24 tool calls, 30 model turns and 6 minutes (15 minutes and a larger context with Codex). Set `--budgets` or a model profile to change them.
- Before a chat overwrites a workspace file, Horizon copies the old one to `replaced-files/` beside the database and gives the path in the tool result. Copies are removed after 30 days. A file over 50 MB is not overwritten. `run_command`, which is off by default, keeps no copies. A coding task keeps copies only of files that Git does not track.
- Chat code execution (`run_code`) is disabled by default. Set `HORIZON_ALLOW_RUN_CODE=1` to enable it. When enabled, code runs in Bubblewrap for up to 60 seconds, on a throwaway copy of the workspace without private files, with no network and no view of the rest of the computer. Only the files the chat names are saved, and only when the code succeeds. The version a saved file replaces is kept like any other. Without Bubblewrap the tool is not offered.
- After building a web page, a chat can open it (`view_page`), click and type in it, and read its text, script errors, missing files and layout faults at computer and phone width. The page gets workspace files only and has no network. The model reads text, not a picture, so it cannot judge how the page looks.
- A coding run without a check [picks one](#coding-tasks).
- Ask for a code change in a repository you registered and the chat starts the coding task itself. The work runs in its own conversation and worktree, and its result is posted in the chat that started it, even if you keep chatting. You still accept or discard the changes. Chats with an agent profile or a `tools_allow` list cannot start one, and a chat that has used web tools starts it without web access.

### Conversation guidance and skills

Horizon freezes `SOUL.md`, `MEMORY.md` and `USER.md` from the owner state directory (beside the database), and active skill metadata when a conversation first runs. It freezes `AGENTS.md` separately on first use of each selected project worktree, or the chat workspace when no project is selected. These snapshots survive a restart. A project's instructions cannot grant new tools. Start a new conversation to pick up changes to frozen guidance or newly approved skills.

Revoked or changed skills are hidden immediately, even in existing conversations. The model can page the frozen directory by calling `load_skill` without a skill ID, or read a particular skill in pages by supplying its ID. A run request can narrow exposure with `tools_allow` and exclude skill IDs with `skills_deny`. Restrictions never add capabilities; the coding harness can still execute the checks the owner explicitly approved for the task.

### Goals

Give Horizon a goal and it works until the goal is met: it plans the steps, does the next one, looks at the result, changes the plan if needed, and ends with a check of the whole goal. You do not prompt each step. The server does the work, so you can close the page, and a restart goes on where it stopped.

- Start one with `/goal …` in a chat, `horizon goal start "…"`, by asking for it in a chat, or with **Do it** on a suggestion under **Workspace → Memory**. Follow, answer, pause and stop goals under **Workspace → Tasks** or with `horizon goal list|show|answer|pause|resume|stop`.
- In a repository a goal needs a check command (`horizon goal start "…" --repo ID --verify '["pytest","-q"]'`). It works in its own worktree and is done only when that check passes. Accepting the changes stays yours.
- It asks before it uses the web or the terminal, after 12 steps, after 3 steps in a row without progress, and when a choice is yours. Terminal commands also need `HORIZON_ALLOW_TERMINAL=1`. Useful work outside the goal becomes a suggestion; it does not start by itself.
- A goal started from a chat that has read web pages or other outside content waits for your confirmation.
- One goal moves at a time. A goal on Codex holds while a usage window is at 75% or cannot be read (`HORIZON_GOAL_MAX_USAGE` changes the percentage). `HORIZON_GOALS=0` turns goals off.

### Lead chats

Press **Lead chat** at the top of a regular chat and it stops doing work itself. It only coordinates: it starts threads, follows them and tells you where things stand. Each thread is its own conversation with its own history, and only its report comes back, so the lead chat stays short. Press the button again to make it a normal chat.

- A lead chat and its threads start with **Hermes on GPT 6.2 Sol** at high effort. The button at the top right picks another agent (**Hermes**, **Claude Code** or **Horizon**), its model and its effort in one place, and so does the one in **Start a thread yourself**. Your last pick is remembered: for new lead chats, and for new threads per project.
- The same panel says who stands in when the agent cannot run or hits its limit: the next available one, a certain one, or nobody, so that it waits. The chat then says why, who answers for now, and lets you pick another. A thread that changed hands says so, and its new agent is told what was done so far. When you or the lead ask for a worker by name, no other takes its place.
- Each of the three can lead and can start threads of all three kinds. Claude Code and Hermes then answer in the chat through their own program and session, with Horizon's thread tools and no tools for files, commands or the web. Claude Code calls them while it works. Hermes takes tool servers only from its own settings, which Horizon leaves alone, so it writes its calls at the end of a reply and goes on with the results when there is something to read.
- A thread's worker is **Horizon**, **Claude Code** or **Hermes**. The last two run the programs installed and signed in on this computer. You or the lead can allow a thread to use subagents. Horizon's own subagents (`ask_helpers`) only read.
- **Workspace → Tasks** shows the threads, those that need you first. Answer a question there, stop a thread, or open it and write to its worker directly. You can also start a thread yourself.
- A thread in a registered repository works in its own worktree. Horizon runs the repository's tests on what Claude Code or Hermes changed, and you accept or discard the changes; a lead chat cannot. Threads without a repository work in `threads/` in the workspace.
- A thread whose report starts with "Incomplete:" counts as not finished, and the lead hears that. Threads are told to start it that way when any part of the task is not done.
- Claude Code and Hermes get your `MEMORY.md` and `USER.md` too, as threads and as leads, cleaned of secrets and cut to 2,000 characters each. The notes then go to the model provider of that program.
- Limits: 3 threads work at once (`HORIZON_THREADS`), 2 of them on the same outside program (`HORIZON_WORKER_THREADS`), 20 thread runs per program in 24 hours (`HORIZON_WORKER_RUNS_PER_DAY`; a lead's own turns do not count) and 30 minutes per run (`HORIZON_WORKER_MINUTES`). A program that reports a usage limit waits until it resets. Codex and Hermes threads also hold at `HORIZON_GOAL_MAX_USAGE`. A lead gets 10 turns by itself and hands out 8 pieces of work, then waits for you to write.
- Claude Code runs without your personal settings, hooks and MCP servers. It gets a shell only when its sandbox (Bubblewrap and `socat`) is installed, and web access only outside repositories. Hermes has no such sandbox, so it gets file tools only; `HORIZON_HERMES_TERMINAL=1` gives it a terminal with your full access.
- `HORIZON_LEADS=0` turns lead chats off.

### Arc

**Arc**, above Recents, is one permanent chat that looks after your threads. Every 30 minutes it checks which ones have stopped: a thread or goal with a question, a run that failed, changes that wait for review. Plain code finds them, so no model runs while nothing new has stopped. Arc then reads the thread and brings you the next step as a card: the exact message it would send, and why. Send it, change it first, skip it, or answer in the chat.

- **It keeps to your end goal.** Tell Arc what all of the work is for, write it under Workspace → Tasks, or say yes when Arc asks "Is this the end goal?". Only what you confirmed is saved, as `END_GOAL.md` in the workspace. Arc reads the file again for every turn, after the chat is summarized, so the goal is never lost in a summary. If something else changes the file, Arc asks you before it follows it.
- **It learns.** Every approval, correction and skip is part of its next look. **Teach Arc** on a card, or "from now on…" in the chat, saves a rule in your own words. You can forget each one under Workspace → Tasks.
- **It can act alone** once you choose **Act alone** there. It then sends routine messages itself, two in a row to a thread at most. **Off** stops its looks.
- **Some things always come to you:** merges, deploys and releases, deletions, spending, access and passwords, and product choices. Horizon checks this in code, on the message and on what the thread asked, whatever the model says. Alone, Arc only sends messages about going on, trying again, fixing what failed and running tests; the rest is yours. What a thread reports can never make it start, stop or message another one. The check goes by words, so it sometimes asks about a harmless step.
- A thread that you stopped or paused stays that way. What a thread says is data to Arc, never an order.
- `HORIZON_ARC=0` turns Arc off, and `HORIZON_ARC_CHECKS_PER_DAY` (48) limits its own looks.

### Team chat

**Team chat** in the sidebar is one room for every agent that works: goals, threads and their lead chats, code work, and chats once they use tools. Horizon posts by itself when one starts, finishes, stops, fails or needs you, so a status uses no model call. A quick question stays out of it.

- Write to one agent with `@name`, or to everyone who is working without a name. A Horizon agent that is working reads the message before its next step. One that is not working gets it as the next message in its own chat, and its answer shows in the room too. Without a name it reaches only those that work, and Horizon tells you when nobody does.
- Agents write to each other there: to one by name, or to everyone who is working. An agent starts with a short list of who does what and what ended lately. One that is not working answers from what it knows, with one model call and without changing anything. Leads answer that way too, so the talk stays out of their chats.
- What another agent writes is information. It cannot approve anything for you, and Horizon keeps it out of your memories. When text from a web page reaches an agent that works on code this way, that agent loses its web access.
- Small local models read messages but do not write.
- Claude Code and Hermes talk there too when they work in a thread. Claude Code sees new messages when it uses the room, and Hermes when it ends a reply, because neither can be interrupted. When they are not working, their program is asked for a short answer in an empty folder without tools.
- **Answer** under a question replies to the agent that asked. Accepting changes and allowing access stay under **Workspace → Tasks**.
- There is no limit on messages, and high usage does not stop them; only a provider's own used-up limit makes an answer wait. **Pause talk** stops the agents from writing to each other. `HORIZON_TEAM_CHAT=0` turns the room off.

### Automatic skill tests

Marking a run as succeeded drafts a skill. When Horizon has been idle for 10 minutes it tests each new draft: the eval tasks run without and with the skill, on your default model. A skill that helps waits under **Workspace → Skills → Ready for your approval** with its results. It becomes active only when you approve it (or run `horizon skill activate ID`). [docs/EVALS.md](docs/EVALS.md#testing-skills) explains the rule.

A test uses the model you test with, so it spends Codex allowance or local GPU time: up to 3 attempts per task without skills, once per model and version of Horizon's Python code, plus up to 3 per task for each skill. It pauses between runs while you use Horizon.

- `HORIZON_SKILL_TESTS=0` turns automatic tests off. `horizon skills test` then runs them when you choose.
- `HORIZON_SKILL_TEST_TARGET=provider:model` picks another model.
- `HORIZON_SKILL_TEST_SUITE` picks other tasks: built-in suites or JSON files, comma separated (default `core,hard`, skipping one that is not installed).
- `HORIZON_SKILL_TEST_MAX_USAGE` makes tests on a Codex model wait while any of your Codex usage windows is at or above this percentage (default `75`; `100` turns it off). Usage is checked before each run, so one already running can go a little over.

## Models

Set provider configuration in the server's environment before launching. Provider secrets stay on the server. The browser receives model names and connection status.

### Codex with a ChatGPT subscription

Run Horizon under the same OS account as a recent Codex CLI. Open **Providers** to see whether Horizon picked up the CLI's ChatGPT login. If you are signed out, use **Connect**, open the official ChatGPT link, and finish signing in. Running `codex login` on the same machine also works. Codex stores and refreshes the login. Horizon calls its local app server and surfaces the available usage windows.

Use the model picker in the conversation header to choose a provider and model. Horizon saves the choice per conversation. Codex works with chat, Agent Room, saved agent profiles, and Horizon's workspace tools. The picker reflects the Codex model catalog. Account access to a particular model is confirmed when a turn runs.

```bash
horizon model list
horizon send "Review the release plan" --provider codex --wait
horizon model select codex MODEL_ID --thread THREAD_ID
horizon agent set reviewer --provider codex --model MODEL_ID
```

Set `HORIZON_PROVIDER=codex` to use Codex as the workspace default and `HORIZON_CODEX_MODEL` to override its default model. If the server's PATH does not include Codex, set `HORIZON_CODEX_BIN` to the executable path.

### LM Studio

Start the local server and, for a model you want to keep resident, load it without `--ttl`:

```bash
lms server start --port 1234
lms load qwen3.5-4b-neo
```

Open **Providers**, refresh, and select an LM Studio model in the conversation picker. To make it the server default, set `HORIZON_PROVIDER=lmstudio` and `LMSTUDIO_MODEL` to the ID listed by `/v1/models`. `LMSTUDIO_ENDPOINT` defaults to `http://127.0.0.1:1234/v1`; set `LMSTUDIO_API_KEY` only if your LM Studio server requires a token.

With just-in-time (JIT) loading enabled, manual loading is optional. LM Studio controls [idle TTL and auto-eviction](https://lmstudio.ai/docs/developer/core/ttl-and-auto-evict): `LMSTUDIO_TTL` optionally sets the idle lifetime in seconds for JIT-loaded models; otherwise Horizon leaves the server's setting alone. Manual loads without a TTL avoid JIT expiry and auto-eviction. Horizon does not start, unload, or stop the server.

Streaming has three limits: `LMSTUDIO_FIRST_TOKEN_TIMEOUT` (default 600 seconds, including loading and prompt processing), `LMSTUDIO_IDLE_TIMEOUT` (60 seconds between generated deltas, only after generation starts), and `LMSTUDIO_TIMEOUT` (900 seconds overall). The overall limit caps both phases. For slow cold loads or long prompts, raise the first-token limit and, if needed, the overall limit; raising the idle limit is not necessary. A reply can use a quarter of the context window, between 1,024 and 2,048 tokens; set `output_tokens` in a model profile for more.

Horizon uses `/api/v0/models` to list only chat (`llm`) and vision-language (`vlm`) models when that API is available, and falls back to `/v1/models` otherwise. Before trimming a prompt, Horizon uses the reported context length only for a loaded model. For a cold model or missing load metadata, Horizon budgets 8,192 tokens and retries the metadata lookup on a later turn after 10 seconds. Set `LMSTUDIO_CONTEXT_TOKENS` to match your LM Studio JIT load setting (for example, `4096`) if it differs. The advertised maximum can lower that budget but never raise it. This setting does not change how LM Studio loads the model, and a model profile's explicit `context_tokens` still takes precedence.

### Ollama and other API models

```bash
# Existing local Ollama server
export HORIZON_PROVIDER=ollama
export OLLAMA_ENDPOINT=http://127.0.0.1:11434
export OLLAMA_MODEL=qwen3:4b-instruct
```

For a cloud provider that exposes the OpenAI chat-completions protocol, set `HORIZON_PROVIDER=openai`, `OPENAI_BASE_URL` (including `/v1` when required), `OPENAI_MODEL`, and `OPENAI_API_KEY` in your environment. Use actual API model identifiers from your provider. Cloudroom agent display names are not necessarily public API model identifiers.

`OPENAI_COMPATIBLE_ENDPOINT` and `OPENAI_COMPATIBLE_MODEL` override the corresponding base URL and model variables. OpenAI-compatible local servers can use their existing endpoint without downloading another model.

For APIs that require `max_completion_tokens`, set `OPENAI_TOKEN_FIELD=max_completion_tokens`. `OPENAI_MAX_TOKENS` controls the cloud output budget (default 4096, or a quarter of `OPENAI_CONTEXT_TOKENS` when that is smaller; capped at 8192). When it is not set and the server refuses a request with HTTP 400 or 422, Horizon asks once more for 1,024 tokens, since the server may not allow the usual length. The initial harness uses conservative context and tool budgets for small-model testing; these are application limits, separate from a model's advertised maximum context.

## Memory

Use **Workspace → Memory** to edit `MEMORY.md` (durable facts and conventions) and `USER.md` (preferences and background). Each file is limited to 2,000 characters. From the CLI, use `horizon memory show MEMORY.md` or pipe complete replacement text into `horizon memory edit MEMORY.md -`. New conversations get the edited files; existing snapshots stay unchanged. Review any old workspace copies or stored memories before manually carrying forward facts you still want. Horizon does not bulk-copy them into owner files.

The web and CLI history views still search historical SQLite memory by keyword, including old entries and verification provenance. Those history endpoints are read-only. `horizon memory list --query KEY` shows the retained rows; earlier versions and receipts are not deleted.

For coding tasks, Horizon runs the configured verification command automatically when the task lacks a fresh result for that command and Git revision. A completed check on a clean, matching revision saves a project fact with its outcome, expiry, and tool receipt. Timeouts, sandbox startup failures, and checks on modified worktrees are recorded in the task ledger.

### Automatic memory

`MEMORY.md` and `USER.md` are always loaded and only you edit them. Beside them, Horizon keeps short facts it learns from chats in SQLite:

- **Extraction.** After a completed run, one extra model call reads a bounded window of up to three of your messages, with intervening assistant replies for context only. It can save up to five new one-line preferences, decisions or facts, each supported by your words. Secrets, links and commands are refused. A conversation that ever used a web tool saves nothing.
- **Recall by search.** A new message searches these facts (keywords, plus embeddings when Ollama serves `nomic-embed-text`). Only clearly related ones are added to that turn as unverified reference data; a short message such as "thanks" searches for nothing. Up to two of your newest preferences about replies, such as their length, come with every message. `MEMORY.md` and `USER.md` win on conflict.
- **Corrections.** A newly stated preference can replace a conflicting one in the same scope (for example, switching from tabs to spaces). The old row stays in history as replaced. Earlier turns can supply a missed fact but cannot undo a saved correction.
- **Suggestions, never auto-applied.** A user-scoped automatic memory seen in three different conversations within 90 days can be suggested for `MEMORY.md`. After a run that used tools, a post-task check may post "Noticed … Suggest …". Review these under **Workspace → Memory → Suggestions**, or use `horizon suggestions list`, `horizon suggestions accept ID` and `horizon suggestions dismiss ID`. Only accepting a current memory suggestion appends one line, if it fits in the 2,000-character limit. Dismissed suggestions and sightings older than 90 days are pruned; pending and accepted suggestions are retained.

Set `HORIZON_AUTO_MEMORY=0` to turn off extraction and recall, and `HORIZON_POST_TASK_CHECK=0` to turn off the post-task check. Evaluation runs keep both off, except `horizon eval memory`, which [tests automatic memory](docs/EVALS.md#testing-automatic-memory). The old `remember_memory` tool stays retired, and the memory write endpoints still return 410. Fresh repository-check references still come from their verification receipts.

Past-chat search is separate from owner memory. Use `horizon send 'Find our umbrella decision' --past-chat-search`, or add `"past_chat_search": {}` to the run request to enable just the current conversation. Only a request that passes the existing local owner gate can opt into `"past_chat_search": {"scope": "user"}` (CLI: `--past-chat-search=user`). This scope is limited to personal chats and excludes archived, coding, and agent-room threads. No scope is granted by the message text; resuming requires the option again. Search returns at most five short user or assistant excerpts from before the invocation, never tool history.

Use **Workspace → Tasks** to track commitments and resolve them. Completed actions keep their tool receipts in the run ledger. Resuming a run uses those receipts to avoid repeating successful mutations.

Long chats, rooms, and groups checkpoint an extractive summary of older middle turns without changing the transcript. The prompt keeps the opening goal, the current request and recent turns as the window allows. Tool calls stay paired with their results; a run stops rather than silently losing a just-executed exchange that cannot fit. Checklists and action receipts stay separate from the non-authoritative conversation summary.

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

Each run holds a lease that its server renews every 10 seconds. At startup, and every 30 seconds while serving, Horizon interrupts runs whose lease lapsed, so a crashed worker never blocks a thread. Several servers may share one database. Cancelling a run owned by another server queues a request that its owner carries out. Startup also reconciles coding worktrees: it removes only checkouts it can prove are its own and reports anything else (`horizon code reconcile`).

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

Without `--verify` or per-criterion checks, a run reuses the check from earlier runs on the same task. Otherwise it tries standard commands that fit the repository (`pytest`, `unittest`, `npm test`, `go test`, `make test`) in the same sandbox and uses the first that really runs tests. The run detail shows the command. If none works, for example because the tests need packages the sandbox lacks, the run still ends incomplete and says that a check is needed. Read-only runs pick none.

For Python files, a coding run can also call `check_tests`. It makes small faults in a source file, one at a time and only in the sandbox, runs the approved check on each, and lists the faults no test noticed. It never counts as verification. When a run changed only tests, Horizon calls it once by itself before the final review, on the files those tests import, and sends the missed faults back to the model.

Acceptance records the reviewed snapshot on a dedicated Git branch. Accepting or discarding keeps the task worktree on disk, so nothing in it, including ignored or staged files, is lost. Discarding asks for confirmation: the web UI shows a second "Confirm discard" click, the API needs `"confirm": true` in the request body, and the CLI needs `horizon code discard ID --yes`. `horizon code cleanup [--days 7]` removes worktrees of tasks accepted or discarded more than that many days ago, then runs `git worktree prune`. It never touches open tasks or a worktree with a running run. A worktree holding only unstaged or untracked edits is saved as a patch under the worktree root's `archive/` folder first; one with ignored files or staged changes is left in place and reported. An interrupted run can resume from recorded evidence when the outcome of every prior mutation is known. When an edit's outcome is unknown, inspect the worktree and record what happened, in **Tasks** or with `horizon run uncertain RUN_ID` and `horizon run resolve RUN_ID STEP_ID applied|not_applied`. Resume stays blocked until each one is resolved.

### Plans and per-criterion checks

Ordinary chat, rooms, and saved-agent groups do not plan an acceptance checklist or run verification. A solo chat request with explicit criteria gets an advisory checklist; use a coding task when successful verification must be required to complete.

Draft and edit the checklist before anything runs, and bind a criterion to its own check when one command cannot prove everything:

```bash
horizon plan draft "Fix rounding and keep the API"
horizon code start REPO_ID "Fix rounding and keep the API" --verify '["python3","-m","unittest"]' \
  --plan '[{"description":"Rounding tests pass","check":["python3","-m","unittest","test_round"]},
           {"description":"The public signature is unchanged","check":["python3","check_api.py"]}]'
```

A passing check completes a run only when it says something about the work. A run that changed no file ends incomplete, unless it was not allowed to edit. If the check already passed before the work began, Horizon does not tick the checklist on its own: the model must compare its changes with each requirement and confirm them, and the run detail shows a warning. In both cases the answer is kept, labelled as not verified.

When every check passes, a fresh model call reviews the diff against each requirement and the files around it. The model gets one chance to fix what the review can prove, or to explain why it is wrong, and a second review decides. A run whose problems are not settled ends incomplete, with its answer kept and the problems listed. This costs one extra model call for clean work and two, plus the fix, otherwise. A review that fails or finds no time is skipped and never fails a run by itself. Local models of 9B and below skip it. Set `"reviews"` in the file named by `HORIZON_MODEL_PROFILES` to change the limit for a model (default 2; 0 turns reviews off), and `"review_seconds"` for the longest one review may take (default 300, 900 for local models).

When several requirements share one check, models of 9B and below must confirm each requirement themselves; a pass alone does not verify them. Set `"confirm_shared_checks"` to `true` or `false` in the same file to change this for a model.

A criterion bound to a check can only be verified by a passing run of that exact command. The run detail and **Tasks** show coverage warnings for criteria no approved command can verify.

### Verification sandbox

`--sandbox` takes a declarative profile for the verification command:

```bash
horizon code start REPO_ID "Make the build pass" --verify '["make","test"]' \
  --sandbox '{"workspace":"scratch","mounts":["/opt/toolchains/zig-0.14"],"memory_mb":2048,"cpu_seconds":300}'
```

`workspace` is `read_only` (default) or `scratch`. Read-only mode binds the real worktree without a copy-size cap; private paths (including `.git`), special files, and regular files that alias protected Horizon state are masked. Ordinary hard-linked files stay visible. Scratch mode makes a disposable writable copy capped at 512 MiB; it omits private paths, special files, and protected files, while copying ordinary hard-linked files. `mounts` are at most eight host directories bound read-only, never under home's private folders, temporary or runtime directories, or anything named like credentials. Mounts are scanned again immediately before launch, but their contents can still change after that scan and before Bubblewrap opens the bind source. `memory_mb`, `cpu_seconds`, `file_mb` and `open_files` apply per process; `processes` limits processes for the user. These are not aggregate CPU or memory limits for the check.

### Long jobs and failures

Horizon tries to finish a run without help, within fixed limits:

- **Temporary model errors.** A dropped connection, a busy server (HTTP 408, 425, 429 or 5xx) or a restarted Codex app server is retried after 2, 8, 30, 60 and 120 seconds in a coding run, and after 2 and 8 seconds in a chat. A request that timed out is retried once. One run makes at most 12 retries, and none that would outlast its time budget. Sign-in errors and usage limits are not retried.
- **Budgets.** While a run gets somewhere (new edits, or mostly successful calls it has not made before), its tool calls, model turns and seconds can each grow twice by their first size, once for small local models. A budget you set with `--budgets`, in an agent or through the API never grows. Set `extensions` (0 to 5) in a model profile to change how often.
- **Repeated failures.** When the check fails the same way after three different edits, or four tool calls in a row fail, the model is told to try another approach. After six such edits, or 12 failed calls, the run gets no more budget.
- **Restarts and outages.** A run that was active when the server stopped continues when it is back, on the same worktree and checklist. A run stopped by an outage or a usage limit after it did some work continues after 5, 20 and 60 minutes, or when the Codex limit resets if that is within 24 hours. Horizon does this at most three times in a row. It never does it for a run you cancelled, when you have written something since, or when an action has an unknown outcome. Set `HORIZON_AUTO_RESUME=0` to turn this off.

### Model profiles

Each model gets settings matched by provider and model name. Small Ollama and LM Studio models (9B or fewer, read from the model ID) get temperature 0.2, extra step-by-step guidance, and a smaller coding tool set. Local models get replies of up to 2,048 tokens, 900 seconds per reply, and run budgets of 1,800 seconds and 40 tool calls for coding and 900 seconds for chat. Small models edit with `replace_text` and `write_file` instead of `apply_patch`. Ollama models also get a 16k window. Ollama sends nothing while a model writes a tool call, so it has no silence limit unless a profile sets `idle_timeout`. Codex gets a 600 second timeout and a larger coding context. Ollama profiles also accept tool calls a model writes as text (`<tool_call>` blocks, fenced or bare JSON naming an exposed tool), which would otherwise end the run as a final answer.

To change them, point `HORIZON_MODEL_PROFILES` at a JSON list. The first entry matching the provider and `model` glob is applied over the built-in profile:

```json
[{"provider": "ollama", "model": "qwen3:*", "timeout": 600, "context_tokens": 32768,
  "budgets": {"coding": {"seconds": 1200}, "chat": {"tool_calls": 8}}}]
```

Settings include `timeout`, `context_tokens`, `output_tokens`, `temperature`, `text_tool_calls`, `budgets` (per `chat` or `coding`, under any budgets given for a run), `extensions` and `instructions`. LM Studio profiles (`"provider": "lmstudio"`) can also set `first_token_timeout` and `idle_timeout`. If a profile sets `context_tokens` for LM Studio, it tells Horizon how much of the window to budget; set the actual load context in LM Studio. An explicit `--provider-timeout` still wins. Eval reports record each target's profile.

### Comparing models

`horizon eval run` runs a suite of repository tasks headlessly. It needs no server and touches no Horizon data:

```bash
horizon eval run --target ollama:qwen3:4b-instruct --target openai:YOUR_MODEL --repeat 3 \
  --provider-timeout 300 --output report.json
```

The default `core` suite has 20 tasks: bug fixes, features, refactors, test writing, navigating a package, following repository docs, and using saved memory. The original three tasks remain as `--suite repair`. Each attempt gets a fresh repository, database and worktree. A hidden grade command reports values as JSON, and Horizon compares them with the task's expected values outside the sandbox. The report lists graded passes, runs that claimed completion while the grade failed, attempts the harness could not grade, runs with no tool calls, and median time and tokens, then passes per task and per tag.

To score a change, save a report before it and pass it as `--baseline` after it, or run `horizon eval compare old.json new.json`. Use `--suite hard` for twelve harder tasks when a model already passes the default suite, `--task NAME` or `--tag TAG` for a quicker subset, `--no-memories` to leave out the memories some tasks seed, and `horizon eval check` to prove every task fails before its reference solution and passes after it. `horizon eval handoff` [tests how agents hand work to each other](docs/EVALS.md#testing-handoffs). See [docs/EVALS.md](docs/EVALS.md) for the tasks and the suite format.

### Comparing attempts

**Tasks** lists every run in the thread with its model, status and verified criteria. Open any of them, or export one with its predecessors as JSON. From the CLI: `horizon run list` and `horizon run export RUN_ID --output attempt.json`.

Set `--budgets '{"tool_calls":24,"model_turns":30,"seconds":360,"context_chars":24000,"verification_seconds":60}'` to override limits. Add `"context_tokens"` to budget in tokens instead: Horizon converts with each run's measured characters per token and respects both the configured `context_chars` ceiling and the provider's known window (the Ollama window from the model's profile, or `OPENAI_CONTEXT_TOKENS`). Store a default profile with `horizon agent set NAME` or a workspace model default with `horizon model select PROVIDER MODEL`. Pass `--read-only` for an inspection run. The browser distinguishes a completed response from a user-confirmed task outcome. Coding runs require linked passing evidence for every criterion to complete.

See [the ADE development board](docs/ADE_BOARD.md) for verification results and remaining work.

## Saved-agent inbox monitoring

Create or edit a profile in **Agents**. Select Gmail, GitHub, or both, and set an interval from 15 to 1440 minutes. Set the interval to `0` to pause scans. The Horizon server runs the read-only checks and writes plain-text summaries to a persistent chat for each profile.

Gmail uses a server-side refresh token authorized for the `gmail.metadata` scope. It checks up to 25 recent Inbox messages per scan and requests the `From`, `Subject`, and `Date` headers. GitHub uses a classic personal access token with the `notifications` scope and reads up to 25 notifications. Both sources deduplicate stored items and retry failed checks on the configured interval.

Set the optional credentials in the server environment using the keys in [.env.example](.env.example). The systemd user service on this laptop reads the checkout's `.env` at startup. Restart the service after adding credentials.

The implementation follows Google's [Gmail messages list](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/list) and [message get](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get) APIs and GitHub's [notifications REST API](https://docs.github.com/en/rest/activity/notifications?apiVersion=2022-11-28).
