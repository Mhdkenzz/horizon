# Arc for Android

Arc has one chat and voice composer. It gives the planner the current goal, relevant context, and configured tools. The planner can answer, ask for clarification, or call one or more tools. Arc validates each call on-device, carries it out, and gives the planner the result before it answers. Posting a Slack mention does not count as acceptance or completion.

Arc defaults to short, direct replies. Chat renders headings, emphasis, lists, code, and labeled web links. Pipe tables are shown as readable rows. Arc does not schedule alerts or monitor usage.

## Connections

- **OpenRouter:** Set an API key and a tool-calling model in **Settings**. Arc's public web research uses OpenRouter's search tools.
- **Hermes:** Handles supported tasks on the laptop. Configure its Slack member ID below. Arc 0.6.1 removes the direct gateway connection; old gateway settings and credentials are not used.
- **Boris:** An independent public research option. Arc can use its own web tool, Boris, or both. Recognized private-account requests stay local; mailbox, calendar, and cloud account connectors are not part of this harness.

### Slack handoffs

In **Settings → Slack handoffs**, enter the channel ID and the distinct Slack member IDs for Hermes and Boris, and opt in. In a workspace-wide channel, limited handoffs allow simple city lookups and read-only Calculator or Clock checks. **Allow all supported agent tasks here** also admits laptop observations, supported desktop actions, public research and approved diagnostic follow-ups. This separate opt-in applies only to the selected channel. Its members can see requests and replies. Private account access is not included. Arc refuses Slack Connect and externally shared channels. The existing Arc bot token is reused; a replacement is verified with `auth.test` before saving to Android Keystore. Arc checks channel metadata and bot membership before posting.

If Slack handoffs are off or not configured, Arc reports a blocker without sending a task. Both agents must accept a direct mention from the Arc bot. For Hermes Slack gateways, restrict the channel and use `allow_bots: mentions`, not `all`. Each request gets its own thread and task ID. Arc keeps the task-ID check for structured replies. An ordinary reply from the expected agent in the exact thread shows that the agent replied, not that it finished. For bounded public population lookups, a direct answer naming the requested city and its population can finish the task without a status header. Desktop results still require structured verification. **Cancel** stops waiting; it does not retract the message or stop remote work.

Example: **“What's the best 1B model and can I run it on my laptop?”** Arc can research candidates and ask Hermes for specs if needed. It confirms posting in chat and uses matched replies to answer. Arc does not automatically forward an agent's output as instructions to another agent.

## Delegation skills

- **Arc:** Answer advice and general questions directly. Ask when an action's device or target is unclear. Split clear requests across delegates; do not send the transcript or unrelated clauses.
- **Hermes:** Read CPU, RAM, GPU, live reachability or a current CPU temperature when available. Also supports explicit window placement, opening a named installed app, and checking open apps. Hardware checks need a private channel or expanded handoffs in the selected channel. Arc can reuse reported specs for up to seven days, but never reuses a past temperature or reachability reading.
- **Boris:** Research public information; don't access private accounts or drive the laptop.

Say **“Remember that focus setup means open Calculator on my laptop.”** Arc saves the shortcut without running it. Later, **“focus setup”** uses the same permission and routing checks as the full request. Arc also remembers when Hermes asks for clarification and requests more detail instead of resubmitting the same task. It saves a bounded set of shortcuts and temporary clarification markers locally; no model retraining or permission changes. Say **“Forget delegation lessons”** to clear them. This does not delete conversation history.

## Failures and recovery

- Say **“Show Arc failures.”** The on-device journal keeps recent tool, outcome, reason code, time and elapsed duration, not raw prompts, replies, or credentials. Recent outcome summaries help the planner avoid repeating a failed route; they measure completion and connectivity, not answer quality.
- If Hermes returns an unverifiable result, Arc can ask for permission to have Hermes diagnose it and send corrected evidence. **“Yes, ask Hermes”** grants one follow-up for that failure. The offer expires after ten minutes or on another turn. A timeout alone is not a diagnosis or authorization to retry. The follow-up does not rerun the original task or request changes to files, settings, or permissions.

## Automatic routing learning

- Arc estimates relevance, completeness, and evidence in completed public research from Arc web and Boris. It uses recent scores by topic to break ties when both routes fit, and occasionally considers the less-tested route on a normal request. These are model estimates, not fact checks. Explicit agent choices and permission checks still take priority. Hermes remains the laptop specialist.
- An eligible turn can make one short OpenRouter grading call with only the public query and an excerpt of each answer, without chat history or agent labels. For current/latest claims, that call also uses web search/fetch to check first-party evidence; grades are still model estimates, not exhaustive fact-checks. No extra agent requests are made just to learn. Local learning storage holds bounded scores, topic labels, route names, and timestamps. Say **“Show Arc learning”** to inspect it or **“Reset Arc learning”** to clear these scores without touching shortcuts or chat history.

## Background work and privacy

- An Android foreground service owns active work, so Activity pause or recreation does not cancel it. Grant notifications for progress and cancellation outside Arc. The result is saved in the conversation and read by Android TTS when an offline voice is installed. Lock-screen notifications contain no request or result text.
- Slack handoffs wait up to two minutes for replies, without claiming remote cancellation. If Android kills the app process, Arc surfaces interruption rather than replaying the request or claiming success.
- Credentials remain Keystore-backed. Conversation history stays in the existing app-private SQLite database; it is not separately encrypted. The unified transcript includes old route history, but only `openrouter` history can be recalled into OpenRouter. Arc sends only the relevant task to the approved Slack channel, not prior chat or mailbox clauses.

## Build and test

Use JDK 17+ and SDK Platform 36. From `android/`:

```sh
./gradlew assembleDebug assembleDebugAndroidTest lintDebug
out=$(mktemp -d)
javac -d "$out" app/src/main/java/dev/horizon/voice/{ArcOrchestrator,ArcDelegationSkills,SlackTaskSession,ArcReplyFormat,ArcHarness,ArcRoutingLearning}.java \
  tests/{ArcOrchestratorTest,SlackTaskSessionTest,ArcReplyFormatTest,ArcHarnessTest,ArcRoutingLearningTest}.java
java -cp "$out" dev.horizon.voice.ArcOrchestratorTest
java -cp "$out" dev.horizon.voice.SlackTaskSessionTest
java -cp "$out" dev.horizon.voice.ArcReplyFormatTest
java -cp "$out" dev.horizon.voice.ArcHarnessTest
java -cp "$out" dev.horizon.voice.ArcRoutingLearningTest
```

The APK is at `app/build/outputs/apk/debug/app-debug.apk`. For an x86_64 disposable emulator, add `-ParcEmulator` to include its existing wake-word runtime ABI. `connectedAndroidTest` is guarded; use `-PallowConnectedAndroidTest=true` only after confirming the disposable emulator is the **only** connected ADB device. Never run instrumentation on the configured Pixel. Update that phone in place with `adb install -r`; never uninstall or clear app data.

## Arc wake word

Open **Settings → Voice → Turn on wake word** to opt in. The microphone foreground service needs microphone and notification permissions and can be stopped from Settings or its notification. Sherpa-onnx 2.0.3 with the packaged GigaSpeech keyword model processes snippets of audio on-device without saving or sending them. A match triggers an Arc greeting. If Arc is minimized, tap the notification to open it and give the follow-up request. The follow-up uses Android's speech recognizer, which may use a remote service. Wake listening pauses while Arc handles a turn; if Arc is minimized when the reply finishes, listening resumes the next time Arc opens.

The wake runtime and model are Apache-2.0 licensed. Model: `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01`.
