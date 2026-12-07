# Arc for Android

Arc has one chat and voice composer. Greetings can be answered on-device; ordinary conversation uses the existing OpenRouter connection. Arc plans supported desktop and cloud requests locally and hands them off through an approved Slack channel. Posting a mention does not count as an agent accepting or finishing a task.

Arc defaults to short, direct replies. Chat renders headings, emphasis, lists, code, and labeled web links. Pipe tables are shown as readable rows. Arc does not schedule alerts or monitor usage.

## Connections

- **OpenRouter:** Set an API key and a model with web search/fetch support in **Settings**. Existing settings still work.
- **Hermes:** Handles supported tasks on the laptop. Configure its Slack member ID below. Arc 0.6.1 removes the direct gateway connection; old gateway settings and credentials are not used.
- **Boris:** The cloud specialist for public lookups and, once authorized, read-only personal services. A standalone public lookup uses Arc's web tools first unless the user asks Boris. In a combined laptop and public lookup request, Arc assigns the lookup to Boris. Personal calendar, inbox and connected-account requests require a separate verified connector; Arc does not send them to Slack or OpenRouter.

### Slack handoffs

In **Settings → Slack handoffs**, enter the channel ID and the distinct Slack member IDs for Hermes and Boris, and opt in. An additional opt-in, tied to that channel, allows only simple city lookups and read-only Calculator or Clock checks in a workspace-wide channel. Arc refuses Slack Connect and externally shared channels. The existing Arc bot token is reused; a replacement is verified with `auth.test` before saving to Android Keystore. Public channels need `chat:write`, `channels:read`, and `channels:history`; private channels use `groups:read` and `groups:history` instead of the `channels:*` scopes. Arc checks channel metadata and bot membership before posting.

If Slack handoffs are off or not configured, Arc reports a blocker without sending a task. Both agents must accept a direct mention from the Arc bot. For Hermes Slack gateways, restrict the channel and use `allow_bots: mentions`, not `all`. Each request gets its own thread and task ID. Arc keeps the task-ID check for structured replies. An ordinary reply from the expected agent in the exact thread shows that the agent replied, not that it finished. For bounded public population lookups, a direct answer naming the requested city and its population can finish the task without a status header. Desktop results still require structured verification. **Cancel** stops waiting; it does not retract the message or stop remote work.

Example: **“Is Calculator open on my laptop? Also, look up the weather in Chicago.”** Arc sends only the relevant part to each specialist. It confirms posting in chat, waits for matched replies, and posts a follow-up and notification with the outcome. One timeout does not hide the other result. Arc does not automatically forward an agent's output as instructions to another agent.

## Delegation skills

- **Arc:** Answer advice and general questions directly. Ask when an action's device or target is unclear. Split clear requests across delegates; do not send the transcript or unrelated clauses.
- **Hermes:** Do or observe work on the actual laptop. Arc can hand off window placement, opening a named installed app, and checking which apps are open. Hermes must recheck the result; Arc rejects bare success claims or mismatches. Other laptop work such as file operations is recognized but not handed off by this client.
- **Boris:** Use authorized cloud services, not a browser on the laptop. Opening a calendar app window is desktop work; reading the calendar is cloud work.

Say **“Remember that focus setup means open Calculator on my laptop.”** Arc saves the shortcut without running it. Later, **“focus setup”** uses the same permission and routing checks as the full request. Arc also remembers when Hermes asks for clarification and requests more detail instead of resubmitting the same task. It saves a bounded set of shortcuts and temporary clarification markers locally; no model retraining or permission changes. Say **“Forget delegation lessons”** to clear them. This does not delete conversation history.

## Background work and privacy

- An Android foreground service owns active work, so Activity pause or recreation does not cancel it. Grant notifications for progress and cancellation outside Arc. The result is saved in the conversation and read by Android TTS when an offline voice is installed. Lock-screen notifications contain no request or result text.
- Slack handoffs wait up to two minutes for replies, without claiming remote cancellation. If Android kills the app process, Arc surfaces interruption rather than replaying the request or claiming success.
- Credentials remain Keystore-backed. Conversation history stays in the existing app-private SQLite database; it is not separately encrypted. The unified transcript includes old route history, but only `openrouter` history can be recalled into OpenRouter. Arc sends only the relevant task to the approved Slack channel, not prior chat or mailbox clauses.

## Build and test

Use JDK 17+ and SDK Platform 36. From `android/`:

```sh
./gradlew assembleDebug assembleDebugAndroidTest lintDebug
out=$(mktemp -d)
javac -d "$out" app/src/main/java/dev/horizon/voice/{ArcOrchestrator,ArcDelegationSkills,SlackTaskSession,ArcReplyFormat}.java \
  tests/{ArcOrchestratorTest,SlackTaskSessionTest,ArcReplyFormatTest}.java
java -cp "$out" dev.horizon.voice.ArcOrchestratorTest
java -cp "$out" dev.horizon.voice.SlackTaskSessionTest
java -cp "$out" dev.horizon.voice.ArcReplyFormatTest
```

The APK is at `app/build/outputs/apk/debug/app-debug.apk`. For an x86_64 disposable emulator, add `-ParcEmulator` to include its existing wake-word runtime ABI. `connectedAndroidTest` is guarded; use `-PallowConnectedAndroidTest=true` only after confirming the disposable emulator is the **only** connected ADB device. Never run instrumentation on the configured Pixel. Update that phone in place with `adb install -r`; never uninstall or clear app data.

## Arc wake word

Open **Settings → Voice → Turn on wake word** to opt in. The microphone foreground service needs microphone and notification permissions and can be stopped from Settings or its notification. Sherpa-onnx 2.0.3 with the packaged GigaSpeech keyword model processes snippets of audio on-device without saving or sending them. A match triggers an Arc greeting. If Arc is minimized, tap the notification to open it and give the follow-up request. The follow-up uses Android's speech recognizer, which may use a remote service. Wake listening pauses while Arc handles a turn; if Arc is minimized when the reply finishes, listening resumes the next time Arc opens.

The wake runtime and model are Apache-2.0 licensed. Model: `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01`.
