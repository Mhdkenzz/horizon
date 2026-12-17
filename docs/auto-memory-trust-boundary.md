# Auto-Memory Trust Boundary

This document describes what text reaches the automatic memory extraction, recall, and post-task check, and what never does.

## Extraction (after a completed run)

**Reaches the model:**
- The user's own messages from the conversation, concatenated and truncated to **3,000 characters**
- Sanitized via `_sanitize_text()` (removes control characters, normalizes whitespace)

**Never reaches the model:**
- Tool output (can carry outside text from web_search, web_fetch, browser_search, browser_open)
- Any assistant/tool messages — only the user's messages are sent
- Secrets, credentials, links, shell pipelines, commands, code — the extraction prompt explicitly forbids these
- The model's own previous answers or reasoning

**Guard:**
- If the conversation ever used an untrusted tool (`web_search`, `web_fetch`, `browser_search`, `browser_open`), **no automatic memory is saved at all** for that conversation.

## Recall (at the start of a new message)

**Reaches the model (as a "Saved memories" block):**
- Memories found by **keyword search** (must share ≥2 distinctive words with the message, or ≥⅓ of the memory's own distinctive words)
- Memories found by **semantic search** (cosine similarity ≥ 0.55 against the message)
- Combined, de-duplicated, capped at **5 memories**, **1,200 characters** total
- Only `preference`, `decision`, and `note` kind memories (no `fact` kind)
- Excludes `repository_verification` memories and any with keys the run opted out of
- Project-scoped memories only included if they match the current repository

**Never reaches the model:**
- Memories that don't meet the relevance thresholds above
- Superseded/replaced memories
- Verification facts and expired facts
- Memories from other repositories
- The full content of memories that exceed the character cap

## Post-Task Check (after a completed run)

**Reaches the model:**
- Goal (user's prompt), truncated to **600 characters**
- Outcome status (`completed`, `failed`, etc.)
- **Tool log only**: tool names and statuses (succeeded/failed), last **30 steps** — **no tool output**
- Final answer, truncated to **1,000 characters**

**Never reaches the model:**
- Tool output / arguments / results (explicitly filtered out — "tool output can carry outside text")
- The full conversation history
- Any secrets, links, or commands that appeared in tool calls
- The user's raw messages (only the goal summary is sent)

## Summary Table

| Stage | User Text | Tool Output | Tool Names/Status | Secrets/Links/Code |
|-------|-----------|-------------|-------------------|-------------------|
| Extraction | ✓ (3k chars) | ✗ | ✗ | ✗ (prompt forbids) |
| Recall | ✗ (search query only) | ✗ | ✗ | ✗ (filtered by kind) |
| Post-Task Check | ✓ (goal, 600 chars) | ✗ | ✓ (30 steps) | ✗ (filtered out) |

## Invariants

1. **No outside text reaches any of the three calls.** Untrusted tools (web/browser) disable extraction entirely for that conversation.
2. **Only the user's own words support extraction.** Each extracted item must pass `supported_by()` — at least half its distinctive words must appear in the user's messages.
3. **Recall is search-based, not a dump.** Memories must clear relevance thresholds (keyword overlap or semantic score).
4. **Post-task check sees only tool metadata, not tool data.** The checker gets tool names and pass/fail, never arguments or output.