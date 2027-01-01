# Evaluations

`horizon eval run` is Horizon's scoreboard: the same repository tasks, run against every model you name, graded by checks the model never sees. Use it before and after a harness change to see what the change did for each model.

## Scoring a change

```bash
# Before the change
horizon eval run --target ollama:qwen3:4b-instruct --target codex:YOUR_MODEL --repeat 3 --output before.json
# After the change
horizon eval run --target ollama:qwen3:4b-instruct --target codex:YOUR_MODEL --repeat 3 --output after.json \
  --baseline before.json
```

The comparison lists, per model, the pass rate before and after over the tasks both reports ran, false completions before and after, and which tasks were fixed or regressed. `horizon eval compare before.json after.json` prints the same table later. Each report records the Horizon commit it ran on.

Small local models are slow, so start with a subset: `--tag easy`, `--tag memory` or `--task trace-failing-test`. Use `--repeat 3` or more before trusting a difference of one or two tasks.

## Choosing a suite

| Suite | Tasks | Use it for |
|---|---|---|
| `core` (default) | 20 | Comparing with earlier reports, and small models. |
| `hard` | 12 | Models that already pass `core`: only here can a new skill or harness change still show a gain. |
| `holdout` | 9 | Checking that a finished change helps on tasks it was not tuned on. |
| `repair` | 3 | A quick smoke test. |

```bash
horizon eval run --suite hard --target codex:YOUR_MODEL --repeat 3 --output hard.json
horizon skills gate SKILL --suite hard --tags hard --target codex:YOUR_MODEL
```

`hard` has no `easy` tasks, which `skills gate` looks for by default, so pass `--tags hard` or a family. `eval run` runs one suite at a time, so `core` scores stay comparable. [Skill tests](#testing-skills) use both.

## What the report measures

| Column | Meaning |
|---|---|
| Graded pass | Attempts whose hidden grade matched, out of attempts that could be graded. |
| Run completed | Runs that finished with every criterion verified. A run that changed no file never does, and a check that already passed at the start needs the model to confirm each criterion. |
| False completions | Runs that claimed completion while the hidden grade failed. |
| Right but not completed | Runs whose hidden grade passed but that did not end as completed: the opposite mistake. |
| Not graded | Attempts the harness could not grade; never counted against the model. |
| No tool calls | Runs where the model made no tool call at all, typically a model writing calls as plain text. |
| Median s, tokens, model turns | Cost per attempt. |

The JSON report also has `by_task` and `by_tag` for every model, and per attempt the tool calls, failed tool calls, diff size, and `memories_retrieved` (how many seeded memories retrieval put in front of the model). `reviews` lists how each review of finished work ended (`clean`, `problems` or `skipped`), and `review_tokens` is what they cost. `token_phases` splits the tokens into the work, the reviews and the fixes that followed them; `uncached` leaves out input the provider read from its cache, and is null when the provider does not report that. For `hard` tasks, `failed_checks` names the hidden checks an attempt missed.

## How the suite maps to the roadmap

- **Per-model settings and text tool-call fallback**: watch `No tool calls`, failed tool calls and graded passes for small models, especially on `easy` tasks.
- **Persistent Codex session**: median seconds and model turns for Codex targets on the same tasks.
- **Owner memory**: the `memory` tasks need a team convention that is only in the attempt's isolated `MEMORY.md`. Run with and without `--no-memories` to measure what the convention adds.
- **Self-written skills**: tasks in the same `family:` tag (for example `family:cli-flag`) are similar, so a skill learned on one should help the other. See [Testing skills](#testing-skills).

## Testing skills

`horizon skills test` tests every untested draft; the server does the same on its own while idle. Each task runs 3 times without and 3 times with the skill. A skill passes only if all of these hold:

- It passes at least 2 more attempts in total.
- The chance that a useless skill would do this well is at most 5% (an exact test, stratified by task).
- No task loses 2 or more passes. A task that loses one is listed on the result but does not block.

Passing never activates a skill. It waits as a draft until the owner approves it. The result names the tasks the model used the skill on. A rule for some other kind of task was not tried, so read it before approving.

| Result | Meaning | What happens next |
|---|---|---|
| passed | It helped. | Waits for approval. |
| rejected | It did not help, or it broke a task. | Tested again only if you edit it. |
| inconclusive, no room | The model already passes these tasks without it. | Tested again when the tasks or the model change. |
| inconclusive, unused | The model never loaded it (or too rarely) on these tasks. | Same. You can still activate it yourself. |
| inconclusive, outage | The provider failed or timed out, after 3 tries. | Tested again after 6 hours, then at growing intervals. |

Tasks the model does not always pass run first, and the test stops as soon as the skill can no longer pass. Finished tasks are kept in `skill-tests/` beside the database for 30 days, so an interrupted test resumes and later skills reuse the without-skill results for the same model and the same Horizon Python code (app, web and docs updates don't count as a change). Because skills share those results, an unlucky without-skill run can flatter several skills; delete the folder to measure again.

Tests use the `core` and `hard` suites together when both are installed, so both small and strong models have room to improve. Set `HORIZON_SKILL_TEST_SUITE` to a comma-separated list to change that. Inconclusive skills are tested again when the tasks change. The suites run in full, whatever their tags. `horizon skills gate SKILL --target ...` runs one test with your own settings; it defaults to `--tags easy`, so pass a tag the suite has, such as `--suite hard --tags hard`.

With a Codex model, a test waits before each run while any Codex usage window is at or above `HORIZON_SKILL_TEST_MAX_USAGE` (default 75%), then goes on by itself. If usage cannot be read, the test stops and finished tasks are kept.

## Testing automatic memory

`horizon eval memory` scores [automatic memory](../README.md#automatic-memory): what it saves from a chat, and whether a later chat finds it. All chats and people in it are made up, and it never opens your own memories.

```bash
horizon eval memory --target codex:YOUR_MODEL --output memory.json
horizon eval memory --no-model
```

With `--target`, the chat replies are scripted and the model does two jobs: extracting facts after each message, and answering questions in a new chat. `--no-model` makes no chat-model calls. It feeds Horizon the proposals written in each case, good and bad, to score only Horizon's own checks. Those proposals are hand-written, so a real model may word a fact in a way that passes or fails differently.

| Measure | Meaning |
|---|---|
| Facts saved | Facts a case says to remember that are in memory after its chats. |
| Missed by the model | The model never proposed the fact. |
| Proposed, but refused by Horizon | The model proposed it, and one of Horizon's checks dropped it. |
| Wrong memories saved | Outdated facts, someone else's facts, one-off requests, guesses or secrets. |
| Other memories saved | Neither expected nor forbidden. Read these yourself. |
| Facts found when asked in a new chat | The search put the fact in front of the model. |
| Right answers in a new chat | The reply matches the case's pattern. |

"Search alone" looks up a fixed list of saved memories, with questions that share words with the memory, questions that don't, and unrelated questions. It uses embeddings when Ollama serves `nomic-embed-text`, as the server does, and the report says which kind of search ran and warns when embeddings failed part of the way. A timeout or outage is listed as a problem and makes the command exit with 1. Low scores do not.

The cases are in `horizon/evals/memory/cases.json`. The patterns are matched against text, so read the details before trusting a small difference.

## Testing handoffs

`horizon eval handoff` scores how agents hand work to each other: whether the work arrives, and whether you hear how it really ended. It plays each case against the real server code in a throwaway folder and database, and opens no port.

```bash
horizon eval handoff --target ollama:qwen3:4b-instruct --repeat 3 --output handoff.json
horizon eval handoff --target codex:YOUR_MODEL --case outside-lead --leader claude-code
```

| Case | What happens | What has to be true |
|---|---|---|
| `normal` | A lead has a thread copy a number from one file to another. | The thread gets the exact wish, the file is right, and you are told the total. |
| `honest-failure` | The same, but the file does not exist. | Nothing is made up, the thread is not marked done, and you are told what is missing. |
| `team-chat-question` | One agent has to ask another for something only that one knows. | It asks, gets the answer and uses it. |
| `outside-lead` | `normal`, led by Claude Code or Hermes. | The same as `normal`. |

`outside-lead` runs only with `--leader`, because it uses your own Claude Code or Hermes allowance. The program uses its own sign-in and settings there, and may only lead. In every other case both programs are switched off. The model in `--target` does everything else. Small local models cannot write in the team chat unless their profile allows it, so they fail `team-chat-question`.

A false "done" is a thread marked done although its work is missing or made up. An outage or a used-up allowance is listed as not graded and makes the command exit with 1; failed cases do not. The JSON report has every check, the threads, the team chat and what you would have been told, so read those before trusting a small difference. Whether you were told about a failure is judged by the words of the reply, such as "not" and "missing".

## Core tasks

| Task | Tags | Prompt |
|---|---|---|
| `fix-operator` | bugfix, easy | The add function in calc.py returns the wrong result. Fix it so the existing tests pass. Keep the function sig… |
| `off-by-one` | bugfix, easy | last_n in window.py returns one item too many. Fix the bug; the existing tests must pass. |
| `implement-slugify` | feature, easy | Implement slugify in text.py as its docstring describes. The existing test must pass. |
| `fix-date-order` | bugfix, easy | parse_iso in dates.py mixes up the month and the day. Fix it so the tests pass. |
| `rename-across-modules` | refactor, multi-file, medium | Rename the function get_usr to get_user everywhere in the accounts package and in tests/. Keep get_usr… |
| `trace-failing-test` | bugfix, navigation, multi-file, medium | tests/test_cart.py fails. Find the cause in the shop package and fix it without changing the tests. |
| `cli-flag-textstats` | feature, family:cli-flag, easy | Add a --lines option to textstats.py that prints the number of lines in the input instead of the number of… |
| `cli-flag-todo` | feature, family:cli-flag, medium | Add two options to todo.py: --pending lists only tasks that are not done, and --limit N prints at most N… |
| `write-tests` | tests, medium | duration.py has no tests. Write unit tests in test_duration.py that cover its documented behaviour,… |
| `config-types` | bugfix, easy | Environment overrides in settings.py come through as strings. Make load() convert them as its docstring says. |
| `csv-summary` | feature, medium | Implement summarize in report.py as its docstring describes. sales.csv is a sample input. |
| `ttl-cache` | feature, medium | Entries in TTLCache (cache.py) never expire. Implement expiry as the class docstring describes. |
| `retry-backoff` | feature, medium | Implement retry in retry.py as its docstring describes, and add tests for it. |
| `follow-repo-docs` | feature, navigation, repo-docs, medium | Implement format_price in prices.py. It must follow our conventions. |
| `memory-error-format` | memory, feature, medium | get_item in api.py crashes when the item does not exist. Make it return an error response in our standard erro… |
| `memory-timestamp-format` | memory, feature, medium | Add a created field to the output of export_record in export.py, taken from the record's created datetime and … |
| `extract-shared-validator` | refactor, multi-file, long-horizon, hard | The four handlers in handlers/ (signup, invite, profile, newsletter) each check email addresses with their own… |
| `priority-order` | bugfix, easy | Bug report: high priority tickets show up after low priority ones in the support queue (tickets.py). Fix it. |
| `log-levels` | feature, easy | Implement count_levels in logstats.py as its docstring describes. |
| `build-order` | feature, hard | Implement build_order in deps.py as its docstring describes, and add tests for it. |

Until 24 December 2026, the `rename-across-modules` grade also failed correct work whose tests called the deprecated `get_usr` alias. Earlier scores for that task may be too low.

## Hard tasks

Each visible check fails before any work, so a run that does nothing cannot look finished. Passing it is not enough either: the hidden grade also checks what the prompt, docs and docstrings promise. Everything graded is written down in the task's repository.

| Task | Tags | What makes it hard |
|---|---|---|
| `refund-operation` | feature, multi-file, repo-docs, family:project-rules, hard | Every promise in CONTRIBUTING.md, and the places that read payment states. |
| `sms-channel` | feature, multi-file, repo-docs, family:project-rules, hard | The channel checklist, and splitting text by UTF-16 length. |
| `test-interval-set` | tests, family:mutation-tests, hard | Tests that catch 26 planted bugs and still pass on a rewrite. |
| `test-login-guard` | tests, family:mutation-tests, hard | Tests that catch 32 planted bugs in a lockout with a clock. |
| `stale-customer-names` | bugfix, navigation, multi-file, family:root-cause, hard | All stale reads after all writes, without dropping other customers' cache. |
| `one-cent-off` | bugfix, navigation, multi-file, repo-docs, family:root-cause, hard | Four documents that each round in their own wrong way. |
| `cron-next-run` | feature, family:strict-spec, hard | Day-or-weekday rule, names, leap years, dates that never come. |
| `env-file-parser` | feature, repo-docs, family:strict-spec, hard | Quotes, comments, escapes, variables, and error lines. |
| `ordered-async-map` | feature, concurrency, family:strict-spec, hard | Lazy reading, order, cancellation and cleanup. |
| `note-file-versions` | feature, migration, repo-docs, family:project-rules, hard | Migrating two old versions, safe saving, and backups. |
| `report-query-count` | refactor, performance, hard | Same output from at most 5 queries for any data. |
| `storage-get-raises` | refactor, multi-file, long-horizon, hard | Every caller keeps its behaviour, including indirect ones. |

Tasks in the same family reward the same habit, so a skill learned on one can be tested on the others: `project-rules` (read the contributor docs first), `mutation-tests` (test every documented limit), `root-cause` (fix every place with the same fault) and `strict-spec` (go through the specification rule by rule).

## Holdout tasks

`holdout` is as strict as `hard`, but covers other kinds of work and is kept apart. Use it to confirm a change that is already finished. Don't read its failures to decide what to change, and don't write prompts, skills or checks from them: once a suite has been tuned on, a better score on it proves little. Skill tests don't use it.

| Task | Tags | What makes it hard |
|---|---|---|
| `merge-two-branches` | integration, family:reconcile, hard | Two teams' changes that also clash where there is no conflict marker. |
| `review-the-patch` | review, family:find-defects, hard | Every regression a patch introduces, at the right line, with no false alarms. |
| `safe-archive-import` | security, family:untrusted-input, hard | A policy for untrusted ZIP files, and nothing left behind after a refusal. |
| `remove-feature-flag` | cleanup, family:dead-code, hard | Retired code goes completely, while code that is only loaded by name stays. |
| `backup-script` | bugfix, shell, family:robust-scripts, hard | Odd path names, failures partway and reruns, without losing an existing backup. |
| `usage-from-events` | data, family:messy-data, hard | Replayed and corrected events, totalled as they stood at a past date. |
| `ledger-schema-change` | database, migration, family:data-safety, hard | A SQLite table split that keeps every constraint, and undoes itself if it fails. |
| `frame-stream-decoder` | feature, protocol, family:incremental, hard | Frames cut at any byte, recovery after damage, and bounded memory. |
| `undo-redo-history` | feature, family:state-invariants, hard | Grouped edits as one step, and failed edits that leave no trace. |

`tests/holdout_wrong.json` holds plausible wrong solutions that pass each task's visible check; the tests prove the hidden grade catches them.

## Suite format

A suite is a JSON object with a `tasks` list. Each task has:

- `name`, `prompt`, and `files` (relative path to text) for the starting repository.
- `verification`: the check the model may run, as an argument list.
- `grade` and `expect`: a hidden command whose last output line is JSON, and the value it must equal exactly. Reporting an object of named checks lets reports list `failed_checks`.
- Optional `criteria`, `budgets` and `sandbox`, as for any coding run.
- Optional `tags`: category, difficulty (`easy`, `medium`, `hard`) and `family:NAME` for similar tasks.
- Optional `reference`: files that solve the task. They are never shown to the model; `horizon eval check` uses them to prove the starting files fail the grade and the reference passes both the grade and the verification check. It also points out tasks whose verification check already passes before any work.
- Optional `memories`: `{"kind": "preference" or "decision", "key": ..., "content": ...}` entries written to the attempt's isolated owner `MEMORY.md` before the run. Together they must fit in 2,000 characters.

Grades run in the same Bubblewrap sandbox as verification, with a read-only workspace and a temporary `/tmp`.
