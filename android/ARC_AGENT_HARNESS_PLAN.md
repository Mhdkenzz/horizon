# Arc on-phone agent harness: issue report and implementation prompt

## Goal

Make the Android app a single conversational agent named **Arc**. The user speaks or types to Arc; Arc handles ordinary conversation, decides when a specialist is needed, delegates laptop work to Hermes or authorized read-only mailbox checks to Boris, tracks each task, and reports progress and results in the app and through local text-to-speech (TTS). Slack may remain a transport, but a channel mention is not an agent invocation.

## Current problems

- The UI exposes route chips for Arc, Auto, Hermes, Boris, and **Both**. The user wants one Arc conversation and automatic internal routing; the current controls make the user do the agent's orchestration.
- `MainActivity.submitQuestion()` dispatches to OpenRouter or `askSlack()` based on a selected route. `askSlack()` posts one message as Arc, mentions Slack users, then polls the channel thread for up to 90 seconds. It does not create distinct Hermes/Boris agent jobs or provide progress events.
- A request posted to a shared Slack channel tagged Hermes and Boris. Slack reported two replies, both from Hermes; Boris never replied. Hermes said it moved the requested windows, but could not check Gmail or Outlook because both browser sessions were signed out and no mailbox connector was connected. No email was read or changed. Hermes also reported that an audio attachment could not be delivered. The user corrected the result to use a windowed layout. Treat the correction as authoritative and clarify the exact final layout before changing windows again.
- The app's shared Slack thread exposes requests and replies to channel members. Email content must not be sent to a shared channel. Keep mailbox results on-device or use a verified private channel/DM with explicit consent.
- The app should speak results locally while minimized; it must not depend on Hermes successfully attaching an audio file to Slack.

## Required behavior

1. **One Arc interface:** Remove the manual route chips, including **Both**. Keep one chat/voice composer. Arc owns routing; show an activity/progress timeline only when a task is running.
2. **Conversational orchestration:** For casual prompts such as “Hey, what's up?”, Arc answers directly. For laptop actions, Arc acknowledges the specific delegation (for example, “I asked Hermes to move the windows; I'll let you know when he replies”), starts a real Hermes task, tracks it, and reports the verified result.
3. **Real delegation, not mentions:** Discover the existing Cloudroom/Hermes dispatch API and the available Boris/mail integration before implementation. Use a task ID, explicit agent/capability, status events, result, timeout, and error. Do not treat an @mention or a Slack post as proof a task was accepted. If no real Boris dispatch or mailbox access exists, tell Arc to explain the blocker and request the missing authorization rather than silently waiting or claiming success.
4. **Read-only inbox task:** When asked, query the authorized secondary Gmail and Outlook for the newest important/time-sensitive items. Never send/reply, archive, delete, mark, or change settings. Do not include full email bodies or attachments in Slack. If either mailbox is signed out or disconnected, report that precisely; do not claim it was checked.
5. **Desktop task:** Delegate requested display/window changes to Hermes. Before acting, resolve conflicting layout requests; after acting, verify the actual app/window placement on the named displays and report any mismatch. Latest user corrections supersede earlier instructions.
6. **Background completion:** Persist task state across Activity pause/recreation. While Arc is minimized, continue the authorized task, provide an Android progress notification, and speak the final summary locally with TTS. Do not force-stop the app. Handle partial completion and agent timeouts explicitly; one agent replying must not be presented as both agents completing.
7. **Preserve data and secrets:** Keep existing OpenRouter settings, Slack credentials, and conversation history. Never log or print credentials or email contents. Use Android Keystore-backed storage for secrets. Do not uninstall, clear app data, or run `connectedAndroidTest` on the configured Pixel; use a disposable emulator and install updates with `adb install -r`.

## Action plan

1. Inspect current Android UI, routing, `SlackClient`, local conversation storage, Horizon/Cloudroom APIs, and available mailbox connectors. Map the existing message lifecycle and background/TTS lifecycle; do not invent endpoints.
2. Define an Arc orchestration interface and typed task model (capability, request, correlation ID, accepted/running/completed/blocked/failed state, result, timeout). Add behavior-focused tests for direct chat, delegation, partial replies, missing connectors, cancellation, and background completion.
3. Replace route chips with the Arc-only chat and compact task-status cards. Keep configuration secondary. Preserve stored preference keys/data where possible.
4. Implement real Hermes delegation and a verified read-only mailbox path for Boris. Keep private email results local; use Slack only if the discovered integration requires it and the destination is private and authorized.
5. Make background execution and local TTS reliable; provide progress and a clear final result even when a delegate fails or times out.
6. Verify with unit/integration tests and a disposable emulator. On the Pixel, use only in-place `adb install -r`; verify existing settings and credentials remain intact. Do not send test Slack/email messages.

## Paste-ready coding prompt

You are implementing the Arc Android app as a real on-phone agent harness in `android/`. First inspect the current source and available Horizon/Cloudroom integrations; do not guess APIs. The current UI has manual Arc/Auto/Hermes/Boris/Both routes, and `MainActivity.askSlack()` posts a shared-channel message as Arc and waits up to 90 seconds for mentions. This is not delegation. Remove the route selector and make Arc the sole conversational agent. Arc should answer normal chat directly, automatically invoke a real Hermes desktop task when needed, and invoke Boris only through a verified authorized mailbox capability.

Observed failure to reproduce and fix: a shared Slack request tagged Hermes and Boris, but the thread had two Hermes replies and no Boris reply. Hermes reported that Gmail and Outlook were signed out and no mailbox connector was connected; no email was read or changed. Hermes also reported an undelivered audio attachment. The user later corrected the window layout, so do not repeat the earlier fullscreen arrangement without confirming the latest requested target. Add explicit per-agent acknowledgements, progress, timeouts, and partial-result handling so Arc never treats a mention as a completed task or waits silently for a nonresponding agent.

Required UX: the user chats or speaks only to Arc. For delegation, Arc says what it handed to Hermes/Boris and that it will report back. The app shows task progress, continues while minimized, speaks the final result locally via TTS, and reports blockers accurately. Email checks are strictly read-only; do not send, reply, archive, delete, mark, or put full email contents in a shared Slack channel. If Gmail/Outlook authorization is missing, ask the user to connect them; do not claim success. Verify desktop changes on the correct displays and honor the latest correction.

Preserve existing on-device settings, encrypted credentials, and chat history. Do not inspect or print secrets, uninstall, clear data, or run instrumentation tests on the configured Pixel. Use test-first development and a disposable emulator; the project blocks connected tests by default for data safety. Build the APK, install updates only with `adb install -r`, and verify data remains. Do not send test messages to Slack or email. Finish with a concise report of changed files, tests run, and any real integration blocker.
