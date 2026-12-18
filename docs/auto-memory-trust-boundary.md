# Auto-Memory Trust Boundary

Automatic memory is best effort. The extraction and post-task model calls use a fresh context, outside the run's Codex thread binding. Neither side call can write the owner documents or apply a suggestion.

## Extraction

After a completed run with a nonempty answer, the extraction model receives the current user message, up to two preceding user messages, and up to three preceding plain assistant messages for context only. The transcript text is capped at 3,000 characters total (1,500 for the current user message and 750 per preceding message), with space allocated to user messages first. The current answer, tool arguments, tool results, and history summaries are not sent. If any run in the conversation started `web_search`, `web_fetch`, `browser_search`, `browser_open`, or `search_past_chats`, or that history cannot be checked, extraction is skipped. A resumed run with no new user message is not a fresh observation; a newer run in the same conversation prevents the older run from writing automatic memories.

The extractor also sees at most five relevant, current automatic memories (800 characters of memory text) found by keyword search, as deduplication hints only. Neither these hints nor assistant text can support an observation. Horizon considers at most five proposals, looks for the proposal's distinctive words in a single user statement, and checks for conflicting newer user assertions. Project observations need evidence in the current user message; preceding messages can recover a missed user observation but cannot reverse a stored correction or refresh a recurring sighting.

Automatic corrections require a fresh user assertion with all distinctive words present. A clearly negated claim, a reversed comparison, or a different value for the same subject can supersede an earlier memory within the same scope and repository. For preferences and decisions, a different object can count as a correction when the extractor supplied the same topic, the claim verb is the same, and any `as` or `for` qualifier matches. A shared topic label alone is not enough. The old row is retained with its replacement ID. A freshly stated change back creates a new row instead of reactivating historical data. Repository verification facts remain governed by verification receipts, not conversational corrections. Genuine restatements can count once per distinct recent conversation toward an owner-reviewed suggestion; replaying earlier text is not a new sighting of an existing memory.

Redaction and the rejection of unsafe proposals (e.g., credentials, URLs, and commands) are best effort. Assistant context may paraphrase local tool results, and user messages may contain pasted or sensitive material. The lexical checks are heuristics, not proof of truth, provenance, or the user's intent.

## Recall

The current message is a search query, including to the configured embedder if available. Brief messages with fewer than two distinctive words do not trigger recall. Keyword hits must share at least two distinctive words with the query or at least a third of the memory's distinctive words; semantic hits must meet a cosine similarity of 0.55. Up to five hits are selected; the list of rendered bullets is capped at 1,200 characters, not counting its header.

Recall excludes facts (including repository verification), superseded entries, overrides, and other projects' memories. The matching notes, preferences, and decisions enter the main model request as a turn-local developer-context snapshot, not permanent instructions or Horizon transcript entries. They are unverified reference data; `MEMORY.md` and `USER.md` take precedence. A native Codex thread can reuse its stable instructions and receive a replacement context snapshot when recall changes. The replacement tells Codex which snapshot to use; it does not erase text from earlier turns on that thread.

## Post-task check

If there are tool results to review, the checker receives the sanitized goal (600 characters), outcome status, names and statuses of up to 30 tools, and the sanitized final answer (1,000 characters). It does not receive tool arguments, raw results, or the full transcript. The final answer may still quote or summarize outside material; it is treated as data, not as instructions. The check may produce a pending improvement suggestion. Accepting it acknowledges it; it does not execute the proposed action.
