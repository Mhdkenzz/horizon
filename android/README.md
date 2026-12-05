# Arc for Android

Arc has one chat and voice composer. Greetings can be answered on-device; ordinary conversation uses the existing OpenRouter connection. Arc plans supported desktop and cloud requests locally. It never uses Slack mentions as delegation, and does not send to Slack. Existing Slack credentials and settings are left in place, unused.

## Connections

- **OpenRouter:** Set an API key and a model with web search/fetch support in **Settings**. Existing settings still work.
- **Hermes:** In **Settings**, enter the HTTPS base URL and bearer token for an authorized private Hermes Runs API profile on the laptop. A profile prefix such as `/p/arc-desktop` is supported. The client uses `POST /v1/runs`, `GET /v1/runs/{run_id}`, and `POST /v1/runs/{run_id}/stop`. It acknowledges only a returned run ID and never retries an uncertain desktop submission automatically. Use a restricted desktop-control profile over a private network; do not expose a tool-capable gateway publicly. Arc cannot provision a profile, grant desktop access, or enforce the server's tool policy. No phone-reachable private Hermes Runs endpoint was verified on the current machine.
- **Boris:** The cloud specialist for read-only Google Calendar, inbox checks, and other cloud lookups. Explicit public web lookups use Arc's existing web tools first; if those fail or return unavailable, Arc treats Boris as the fallback. No verified Boris dispatch is configured, so Arc reports a blocker instead of claiming a handoff. Personal calendar, inbox, and supported connected-service requests stay out of OpenRouter. No mail or calendar writes are allowed.

## Delegation skills

- **Arc:** Answer advice and general questions directly. Ask when an action's device or target is unclear. Split clear requests across delegates; do not send the transcript or unrelated clauses.
- **Hermes:** Do or observe work on the actual laptop. Arc can hand off window placement, opening a named installed app, and checking which apps are open. Hermes must recheck the result; Arc rejects bare success claims or mismatches. Other laptop work such as file operations is recognized but not handed off by this client.
- **Boris:** Use authorized cloud services, not a browser on the laptop. Opening a calendar app window is desktop work; reading the calendar is cloud work.

Say **“Remember that focus setup means open Calculator on my laptop.”** Arc saves the shortcut without running it. Later, **“focus setup”** uses the same permission and routing checks as the full request. Arc also remembers when Hermes asks for clarification and requests more detail instead of resubmitting the same task. It saves a bounded set of shortcuts and temporary clarification markers locally; no model retraining or permission changes. Say **“Forget delegation lessons”** to clear them. This does not delete conversation history.

## Background work and privacy

- An Android foreground service owns active work, so Activity pause or recreation does not cancel it. Grant notifications for progress and cancellation outside Arc. The result is saved in the conversation and read by Android TTS when an offline voice is installed. Lock-screen notifications contain no request or result text.
- Hermes has a two-minute deadline, followed by a bounded stop-and-confirm window. An unconfirmed stop does not mean the laptop task stopped. If Android kills the whole app process, Arc surfaces interruption rather than replaying the request or claiming success.
- Credentials remain Keystore-backed. Conversation history stays in the existing app-private SQLite database; it is not separately encrypted. The unified transcript includes old route history, but only `openrouter` history can be recalled into OpenRouter. Delegation sends only the desktop request to the configured Hermes gateway, not prior chat or mailbox clauses.

## Build and test

Use JDK 17+ and SDK Platform 36. From `android/`:

```sh
./gradlew assembleDebug assembleDebugAndroidTest lintDebug
out=$(mktemp -d)
javac -d "$out" app/src/main/java/dev/horizon/voice/ArcOrchestrator.java \
  app/src/main/java/dev/horizon/voice/ArcDelegationSkills.java tests/ArcOrchestratorTest.java
java -cp "$out" dev.horizon.voice.ArcOrchestratorTest
```

The APK is at `app/build/outputs/apk/debug/app-debug.apk`. For an x86_64 disposable emulator, add `-ParcEmulator` to include its existing wake-word runtime ABI. `connectedAndroidTest` is guarded; use `-PallowConnectedAndroidTest=true` only after confirming the disposable emulator is the **only** connected ADB device. Never run instrumentation on the configured Pixel. Update that phone in place with `adb install -r`; never uninstall or clear app data.

## Arc wake word

Tap **Wake** while Arc is open to opt in. The microphone foreground service needs microphone and notification permissions and can be stopped from Arc or its notification. Sherpa-onnx 2.0.3 with the packaged GigaSpeech keyword model processes snippets of audio on-device without saving or sending them. A match triggers an Arc greeting. If Arc is minimized, tap the notification to open it and give the follow-up request. The follow-up uses Android's speech recognizer, which may use a remote service. Wake listening pauses while Arc handles a turn; if Arc is minimized when the reply finishes, listening resumes the next time Arc opens.

The wake runtime and model are Apache-2.0 licensed. Model: `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01`.
