# Verification

## Environment

- Execution agents: GPT-6 Luna.
- Independent reviewers: GPT-6.1 Sol.
- Real inference: existing Ollama `qwen3:4b-instruct`, a 4B generation model.
- No additional packages or models were installed.
- Cloud adapters use mocked transport tests; no cloud provider credentials were configured for a live cloud test.
- Tests use temporary databases/workspaces. Browser smoke tests use the new `.horizon/dev-v1.sqlite3` and `.horizon/workspace`, separate from pre-existing Horizon data.

## Real-model checks

| Check | Observed result |
| --- | --- |
| Exact response through provider adapter | `Horizon ready` |
| Browser chat creates and reads a file | Model called `write_file`, then `read_file`, then confirmed `hello.txt` contents |
| Memory across conversations | A fact saved through the Memory panel was correctly recalled in a new conversation |
| Agent Room | Analyst and critic responded independently; synthesizer incorporated their contributions |
| Active room reload | Generation continued; persisted message IDs prevented duplicate responses |
| Stop during generation | UI returned to an editable state and the persisted run became `cancelled` |

## Review

The independent reviews reproduced issues in long-request handling, total context budgets, terminal event replay, concurrent navigation, empty provider responses, room history/mode restoration, and ambiguous JSON persistence. Targeted regressions accompany the fixes. Browser QA also covers tool presentation, file-list refresh, readable typography, and a visible mobile composer.

Run deterministic tests with `.venv/bin/python -m pytest -q`. They do not require a model server or use cloud credits.

Final deterministic result: **37 passed**. JavaScript syntax, Python compilation, and diff whitespace checks pass. Both Sol reviewers confirmed their reproduced defects are resolved. The existing Starlette test client emits one third-party deprecation warning.

This is a development MVP. Memory retrieval uses SQLite full-text search; semantic retrieval, resumable execution after process crashes, hosted authentication, and isolated cloud workers remain future work.
