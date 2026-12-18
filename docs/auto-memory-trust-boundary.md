# Auto-Memory Trust Boundary

Automatic memory is best effort. The extraction and post-task model calls use a fresh context, outside the run's Codex thread binding. Neither side call can write the owner documents or apply a suggestion.

## Extraction

After a completed run with a nonempty answer, the extraction model receives the current user message, sanitized and limited to 3,000 characters. It does not receive the rest of the transcript, the assistant answer, tool arguments, or tool output. If the conversation used `web_search`, `web_fetch`, `browser_search`, or `browser_open`, or the tool history cannot be checked, extraction is skipped.

The input is user text after best-effort redaction, not a guarantee that it contains no sensitive or pasted material. Before saving a proposed observation, Horizon checks that at least half of its distinctive words (and at least one) appear in the user text and rejects conflicting negation or comparisons. It also rejects entries changed by sanitization or recognized as unsafe, such as credentials, links, or commands. These are heuristics, not proof of truth or provenance.

## Recall

The current message is a search query, including to the configured embedder if available. Brief messages with fewer than two distinctive words do not trigger recall. Keyword hits must share at least two distinctive words with the query or at least a third of the memory's distinctive words; semantic hits must meet a cosine similarity of 0.55. Up to five hits are selected; the list of rendered bullets is capped at 1,200 characters, not counting its header.

Recall excludes facts (including repository verification), superseded entries, overrides, and other projects' memories. The matching notes, preferences, and decisions enter the main model request as a turn-local developer-context snapshot, not permanent instructions or Horizon transcript entries. They are unverified reference data; `MEMORY.md` and `USER.md` take precedence. A native Codex thread can reuse its stable instructions and receive a replacement context snapshot when recall changes. The replacement tells Codex which snapshot to use; it does not erase text from earlier turns on that thread.

## Post-task check

If there are tool results to review, the checker receives the sanitized goal (600 characters), outcome status, names and statuses of up to 30 tools, and the sanitized final answer (1,000 characters). It does not receive tool arguments, raw results, or the full transcript. The final answer may still quote or summarize outside material; it is treated as data, not as instructions. The check may produce a pending improvement suggestion. Accepting it acknowledges it; it does not execute the proposed action.
