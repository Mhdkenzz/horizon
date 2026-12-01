# Horizon ADE development board

## Implemented and verified

| Area | Delivered | Evidence |
|---|---|---|
| Shared CLI and browser | Threads and rooms, shared selection, rename/archive/restore, message submission, run inspection, monitoring, cancel and resume, agent profiles, shared model default, memory, and skill drafts. Built-in Horizon CLI skill describes commands and permission boundaries. | Shared API regression coverage and CLI-created runs observed in the browser. |
| Acceptance checklist | Criteria are extracted from exact prompt excerpts, with a prompt-derived fallback and explicit overrides. The workspace updates after tool actions. Coding criteria require a passing command receipt from the current workspace. Edits and more recent checks invalidate stale evidence. | Planner, failed/stale evidence, and live browser checks. |
| Context and tools | Compact action receipts survive context trimming. Large results live in separate artifacts. Tools validate arguments. Agents can search code, read line ranges, discover skills by summary and request details, and retrieve scoped memory. | Long-result, context, validation, and memory tests. |
| Execution and review | Isolated Git worktrees, targeted edits, an approved sandboxed verification command, reviewed-diff digest, branch acceptance, and discard. The source checkout remains intact. | Scripted coding coverage and a live Qwen 4B run accepted through the browser. |
| Recovery and completion | Atomic terminal state, episode and terminal event. Durable steps; restart marks uncertain in-flight steps. Resume preserves the worktree, suppresses exact repeats of confirmed mutations, and refuses unknown mutations. Truncation and budget exhaustion are incomplete. Model steps record timing, finish reason and reported token usage. | Transaction failure, restart, duplicate mutation, truncation and budget tests. |

## Test results

- Final suite **50 passed** with one existing Starlette test-client deprecation warning. JavaScript syntax and Git whitespace checks passed. The offline wheel build verified that the built-in skill and frontend assets ship together.
- Baseline before changes had **35 passed, 2 failed**. The two preexisting runtime failures were resolved.
- A CLI-created thread appeared and became selected in the already open browser without a refresh. A second local server was prevented from taking over the active SQLite database.
- The live `qwen3:4b-instruct` run read `calc.py`, replaced the incorrect operator, passed both existing unit tests, and linked the passing step to its acceptance criterion. Browser review displayed the same criterion, evidence, and one-line diff. Browser acceptance created commit `2bbf8f193edbfb97aee9c58e6075f14d03f0439a` on the disposable repo's Horizon branch. The original checkout stayed clean.
- An earlier live run produced a correct patch and passing tests, but added requirements during planning and correctly ended incomplete. Planning now rejects invented criteria. A second 4B attempt struggled to generate unified diffs and was cancelled. That led to the precise text replacement tool, which the successful attempt used.
- Live testing used the local 4B model. No 8B model was installed, and no cloud-provider run was performed.

## Remaining issues and architectural weaknesses

| Priority | Issue | Next step |
|---|---|---|
| P0 | A passing command proves its own exit status. It may not cover every criterion the model linked. A model can also omit a constraint during extraction. | Let users edit the plan before execution and bind individual criteria to explicit verification assertions. Add plan coverage checks and report what each command demonstrably covered. |
| P0 | Recovery is conservative. Unknown writes block resume. Git worktree setup and SQLite cannot commit as one operation. | Reconcile orphan worktrees and open tasks at startup. Add a review step for reconciling uncertain mutations and a durable checkpoint format. |
| P1 | Verification is Linux-specific, read-only, and uses system tools. Projects needing writable build output, containers, or cached dependencies need more support. | Add a declarative sandbox profile with separate writable build output, controlled dependency mounts, and resource limits. |
| P1 | Small-model quality is measured on one successful live task. Chat task success still depends on the user. | Add a headless evaluation suite of real repo tasks, including test failure and repair, and compare 4B, 8B, and a cloud model on the same tasks. |
| P1 | Local single-user state and in-process execution limit concurrency. Character budgets do not represent every model's token limit. | Add run ownership leases before supporting multiple workers; adopt provider-aware budgeting and deterministic context summaries for longer tasks. |
| P2 | The browser shows the latest run by default. Some administration is CLI-first. | Add a browser run history, profile editor, and CLI event export for comparing attempts. |

## Recommended future skills

1. **Repository orientation** to find project instructions, entry points, and the existing test command.
2. **Verification and repair** to reproduce a failure, choose a small change, and rerun the relevant checks.
3. **Diff review** to map each acceptance criterion to the changed code and evidence.
4. **Run analysis** to turn reproducible failures into regression tasks for comparing models and skills.
