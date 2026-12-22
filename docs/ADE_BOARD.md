# Horizon ADE development board

## Implemented and verified

| Area | Delivered | Evidence |
|---|---|---|
| Shared CLI and browser | Threads and rooms, shared selection, rename/archive/restore, message submission, run inspection, monitoring, cancel and resume, agent profiles, shared model default, memory, and skill drafts. Built-in Horizon CLI skill describes commands and permission boundaries. | Shared API regression coverage and CLI-created runs observed in the browser. |
| Acceptance checklist | Criteria are extracted from exact prompt excerpts, with a prompt-derived fallback and explicit overrides. The workspace updates after tool actions. Coding criteria require a passing command receipt from the current workspace. Edits and more recent checks invalidate stale evidence. | Planner, failed/stale evidence, and live browser checks. |
| Context and tools | Compact action receipts survive context trimming. Large results live in separate artifacts. Tools validate arguments. Agents can search code, read line ranges, discover skills by summary and request details, and retrieve scoped memory. | Long-result, context, validation, and memory tests. |
| Execution and review | Isolated Git worktrees, targeted edits, an approved sandboxed verification command, reviewed-diff digest, branch acceptance, and confirmed discard. Decided worktrees are kept until `horizon code cleanup`. The source checkout remains intact. | Scripted coding coverage and a live Qwen 4B run accepted through the browser. |
| Plan coverage | Checklists can be drafted and edited before a run (`POST /api/plan/draft`, `horizon plan draft`). Each criterion can bind its own check command; only a passing run of that exact command verifies it. Run detail reports per-criterion coverage and warns when no approved command can verify a coding criterion. | `tests/test_coverage.py`. |
| Crash reconciliation | Worktree creation is recorded before `git worktree add` and marked inside the checkout's Git directory. Startup removes only checkouts proven to be Horizon's (path, repository, marker, or untouched and clean including ignored files), reports everything else, and never prunes the repository. People resolve unknown actions as applied or not applied in Tasks or the CLI; an applied edit invalidates earlier verification. | `tests/test_recovery.py`. |
| Verification sandbox | Read-only mode binds the real worktree and masks private paths (including `.git`), special files and aliases of protected state; scratch mode copies a writable worktree with a 512 MiB cap. Both preserve ordinary hard-linked files. Up to eight read-only dependency mounts are scanned for credentials and sockets and revalidated at launch; limits include per-process resources and a per-user process count. | `tests/test_sandbox.py`, `tests/test_review_batch_c.py`, run under Bubblewrap. |
| Headless evaluation | `horizon eval run` runs a suite (default `core`, 20 tagged tasks; `hard`, 12 harder ones) against several `provider:model` targets with fresh repositories, and grades with hidden checks compared outside the sandbox. Reports graded passes, false completions, ungraded attempts, runs without tool calls, median time and tokens, and passes per task and tag. `horizon eval compare` scores a report against a baseline; `horizon eval check` proves each task is solvable and unsolved. | `tests/test_evaluation.py`, including forged-grade cases and a sandboxed check of every built-in task. |
| Leases and budgets | Runs hold renewable leases; expired runs are interrupted at startup and while serving, so several servers can share a database. Cancellation crosses workers. `context_tokens` budgets use the provider's window and a measured characters-per-token ratio, reserve room for tool schemas, and keep the newest tool result. | `tests/test_leases_budgets.py`. |
| Run history and export | Tasks lists every run in a thread, opens any of them, and exports a run with its predecessors as JSON (`horizon run export`). The profile editor can mark a profile read-only and delete it. | API test plus a headless-browser check of resolving an unknown action and resuming. |
| Recovery and completion | Atomic terminal state, episode and terminal event. Durable steps; restart marks uncertain in-flight steps. Resume preserves the worktree, suppresses exact repeats of confirmed mutations, and refuses unknown mutations. Truncation and budget exhaustion are incomplete. Model steps record timing, finish reason and reported token usage. | Transaction failure, restart, duplicate mutation, truncation and budget tests. |

## Test results

- Harness work in December 2026: the suite grew from **92 to 171 passed** (one existing Starlette deprecation warning). The new browser flow was checked in headless Chromium: an interrupted edit appeared under unknown outcomes, resolving it enabled Resume, and the resumed run joined the run history with no console errors.
- Final suite **50 passed** with one existing Starlette test-client deprecation warning. JavaScript syntax and Git whitespace checks passed. The offline wheel build verified that the built-in skill and frontend assets ship together.
- Baseline before changes had **35 passed, 2 failed**. The two preexisting runtime failures were resolved.
- A CLI-created thread appeared and became selected in the already open browser without a refresh. A second local server was prevented from taking over the active SQLite database.
- The live `qwen3:4b-instruct` run read `calc.py`, replaced the incorrect operator, passed both existing unit tests, and linked the passing step to its acceptance criterion. Browser review displayed the same criterion, evidence, and one-line diff. Browser acceptance created commit `2bbf8f193edbfb97aee9c58e6075f14d03f0439a` on the disposable repo's Horizon branch. The original checkout stayed clean.
- An earlier live run produced a correct patch and passing tests, but added requirements during planning and correctly ended incomplete. Planning now rejects invented criteria. A second 4B attempt struggled to generate unified diffs and was cancelled. That led to the precise text replacement tool, which the successful attempt used.
- Live testing used the local 4B model. No 8B model was installed, and no cloud-provider run was performed.

## Remaining issues and architectural weaknesses

The P0 to P2 items from the previous board are implemented above. Each change was independently reviewed by a separate model through the Codex CLI, over six rounds, and every finding was fixed or is listed here.

| Priority | Issue | Next step |
|---|---|---|
| P1 | Small models still struggle on this laptop. With the default 90-second provider timeout, Qwen 4B passed 0 of 3 repair tasks because every model call timed out. With `--provider-timeout 300` it passed 1 of 3 by the hidden grade (fix-operator). All three runs used up the 360-second run budget after 5 or 6 model turns, about 11k to 13k tokens each, so none verified its criteria or claimed completion, and there were no false completions. | Give local models a longer run budget in the suite, add an 8B and a cloud model, and grow the suite past three tasks. |
| P1 | Sandbox now limits processes per user and caps the scratch-copy size, but has no aggregate CPU or memory limit; process limits are not cgroups. | Use cgroups (systemd-run --user --scope) where available. |
| P2 | Approved dependency mounts are rescanned immediately before launch, but their contents can still change between that scan and Bubblewrap opening the bind source by path. | Bind by file descriptor once Bubblewrap supports it. |
| P2 | Worktrees created before this change have no ownership marker, so startup reports rather than removes them. A creator killed during `git worktree add` can leave its Git child running after startup marked the task failed. | Remove reported checkouts by hand; a later cleanup can retry. |
| P2 | Leases depend on wall-clock time across servers. | Keep servers on one host or with synchronized clocks. |

## Recommended future skills

1. **Repository orientation** to find project instructions, entry points, and the existing test command.
2. **Verification and repair** to reproduce a failure, choose a small change, and rerun the relevant checks.
3. **Diff review** to map each acceptance criterion to the changed code and evidence.
4. **Run analysis** to turn reproducible failures into regression tasks for comparing models and skills.
