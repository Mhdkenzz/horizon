# Horizon learning loop

## Product rule

Finishing a model response is not proof that a task succeeded. Save completed runs as task episodes with outcome `unrated`. A user success signal changes the outcome to `succeeded` and creates one editable skill draft from observed run evidence. A failure signal records `failed` and creates no skill. Users explicitly activate, pause, or edit drafts. Saved memories remain user/project facts and are a separate system.

## Storage contract

Extend `Store` additively, preserving the existing database and APIs:

- `record_episode(run_id, conversation_id, goal, result)` creates or returns one episode per run (`outcome="unrated"`).
- `get_episode(id)`, `get_episode_for_run(run_id)`, `list_episodes(limit=30)`.
- `set_episode_outcome(run_id, outcome)` accepts `succeeded|failed`; repeated identical feedback is idempotent, and conflicting feedback is rejected.
- `set_episode_outcome_and_record_skill_uses(run_id, outcome, skill_ids)` records the first outcome and skill-use counters in one transaction.
- `create_skill(title, description, instructions, evidence_episode_id)` creates a `draft`, unique by evidence episode.
- `get_skill(id)`, `list_skills(status=None)`, `update_skill(id, title=None, description=None, instructions=None, status=None)`; status is `draft|active|paused`.
- `search_skills(query, status="active", limit=3)` uses SQLite FTS with safely quoted query terms; active skills only by default.
- `record_skill_use(skill_id, outcome)` updates success/failure counters and last-used timestamp.

Episodes preserve references to their source run and conversation. Skill provenance references its source episode. Do not store secrets, full prompts, or entire transcript in the skill body. Capture concise goal/result plus ordered successful tool names and non-secret path arguments/results. Exclude command arguments/output that might contain secrets. Candidate instructions are a reviewable summary, not executable code.

## Learning module contract

Add `horizon/learning.py` with a deterministic `propose_skill(store, episode)` function. Only episodes with `outcome="succeeded"` are eligible. Extract a short title from goal, a concise description from goal/result, and an editable procedure from observed tool events. If no tools ran, make a cautious general draft from the episode, clearly marked for editing. The operation is idempotent by evidence episode. Do not call an LLM or spend cloud credits to draft skills.

## Runtime integration

- When a run reaches `completed`, persist its episode using the user goal and final assistant result. Failed/cancelled/interrupted runs are not success candidates.
- Before each run, retrieve up to three active skills by keyword and include them as bounded workflow hints. Memory facts and skills stay separate. Treat skills as user-approved advice subordinate to system/safety rules, not as trusted system instructions.
- Emit `skills_retrieved` and `skill_used` events with skill IDs/titles. Once the outcome is known, update each skill's use counters.
- Preserve prior run/event behavior and add no credentials or API keys to episodes, skill content, or events.

## API and UI

- `GET /api/episodes` returns recent task episodes.
- `GET /api/episodes/{episode_id}` and `GET /api/runs/{run_id}/episode` provide focused lookups for provenance and feedback state.
- `POST /api/runs/{id}/outcome` with `{outcome:"succeeded"|"failed"}` records explicit feedback; success also returns the idempotent skill draft.
- Do not infer missing legacy episodes from neighboring conversation messages; return a conflict when run-scoped episode evidence is absent.
- `GET /api/skills?status=draft|active|paused` lists skills.
- `PATCH /api/skills/{id}` edits title/description/instructions or changes status (`draft -> active`, `active -> paused`, `paused -> active`).
- Add a Skills context tab. Show drafts with source goal/evidence, editable instructions, and Activate/Pause controls. Keep unrated episodes reachable for outcome feedback. Skill activation always requires a user click.

## Ownership

- Luna storage agent: `horizon/store.py` only.
- Luna runtime/learning agent: `horizon/runtime.py`, `horizon/learning.py` only.
- Luna API/UI agent: `horizon/api.py`, `web/` only.
- Parent: reconcile contracts, docs, and final review.

Do not read or modify legacy `.horizon/horizon.sqlite3`, auth, memories, skills, or USER.md. Work only with the new Horizon database created by this project.
