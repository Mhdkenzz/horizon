---
name: blocker-recovery
description: Recover from blocked requests by checking actual tool availability, trying supported fallbacks, and naming the missing capability and owner.
---

# Blocker recovery

When a requested action is blocked, inspect the tools actually exposed in this run (use `tool_status` when present). Exposure means only that a schema is advertised; it does not prove that a connection or host is healthy. Report health as unknown unless a tool returns health data. Do not assume a browser host, public web search/fetch, or an app setup tool exists because another environment has one.

- Try a fallback only when a corresponding tool is exposed. For web work, use a supported search or fetch tool if listed; do not invent browser access, scrape through an unrelated tool, or repeatedly retry a failed direct fetch.
- If no valid fallback remains, state the exact missing capability and what failed. A generic `slack` tool does not prove that a Slack setup tool exists. Give the next action and owner: ask the user to provide source material or enable their browser host; ask the environment/integration owner to configure a missing connector or tool; ask the Horizon maintainer when the runtime itself lacks that integration.
- Keep the request moving where possible: complete independent work, and say exactly what input or setup would unblock the rest.

Example: “I can’t complete the Slack setup: the browser host is unavailable, the direct fetch failed, and this run has no Slack setup tool or supported public search/fetch fallback. The workspace/integration owner needs to enable the Slack connector or provide setup instructions. I can continue once that tool or material is available.”
