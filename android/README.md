# Arc for Android

Arc has one composer for typing and voice, and a chat split into channels. It gives the planner the current goal, relevant context, and configured tools. The planner can answer, ask for clarification, or call one or more tools. Arc validates each call on-device, carries it out, and gives the planner the result before it answers. Posting a Slack mention does not count as acceptance or completion.

Arc writes like a person texting back: short, plain sentences with the source linked in the text. Chat renders headings, emphasis, lists, code, and labeled web links. Pipe tables are shown as readable rows. Arc does not schedule alerts or monitor usage.

## Channels

The menu button opens the channel list. **Everything** is the main channel and holds all earlier history. **New channel** makes one for a single subject, with an icon and an optional description. Tap a channel to open it; hold it, or tap its name in the header, to edit or delete it. Deleting a channel also deletes its messages for good.

- A reply goes to the channel its message was sent in, also if you have moved on. A dot marks a channel with a reply you haven't seen, and tapping Arc's notification opens that channel.
- Arc works on one request at a time, so a message sent while it is busy in another channel waits, and messages from two channels never share a reply. Unsent text stays in its channel until Arc is closed.
- The model is told the channel's name and description, and remembers only what was said in that channel. The main channel can recall every channel.

`ArcChannels` is the interface for all of this; every change it makes also updates the screen. The database moves to version 2 on first start. An older Arc can't open it after that, so don't install an earlier build over this one.

## Sending several messages

Keep typing while Arc works. Messages sent in a row get one reply that covers them all, including any that arrive while Arc is still thinking or waiting for an agent: Arc drops whatever it had decided and thinks again with the new message, so "actually, don't" counts if it arrives before the handoff is sent. Approvals, private requests and commands Arc handles itself (shortcuts, **Show Arc failures**) are answered separately, in order. A laptop action must be authorized by one whole message, never by words from several. Arc reads replies aloud only in voice chat. Replies to typed messages and to the microphone button are silent.

A sent message appears at once, before Arc saves it. While Arc works, the end of the chat shows **Seen** and typing dots. Each new step, such as *Boris is looking that up*, takes the dots' place for up to five seconds. A stop button in the text box ends the current reply at once, also while you're typing; waiting messages are still answered. A correction sent while Arc works through several steps is read before the next step is sent. If Android stops Arc, messages it never got to return to the text box instead of being sent later. A reply may offer one follow-up as a button; tapping it sends that text as your message.

## Voice chat

Tap the waveform button at the top right to talk with Arc hands-free in the open channel. Arc listens, answers aloud, then listens again. Tap the orb to interrupt a reply or cancel a slow question. Say **“stop”** or **“goodbye”**, press back, or tap **End voice chat** to leave. After three silent tries the microphone rests until you tap the orb, or, if the wake word is on, voice chat closes and Arc waits for “Arc” again. Leaving the app ends voice chat, so the microphone never stays open behind another app. Answers in voice chat are phrased for listening and are saved in the same channel.

Arc speaks with [Pocket TTS](https://github.com/kyutai-labs/pocket-tts), a neural voice that runs on the phone: no account, no cost, and no text or audio leaves the device to produce speech. It starts playing about three frames (a quarter of a second of speech) into a sentence and keeps making the rest meanwhile. If the phone can't keep up, Arc finishes each sentence before playing it. It speaks English, in a British man's voice. If the model can't run, Arc falls back to Android's offline voice. Speech recognition is still Android's, which may use a remote service.

The build downloads the voice models once (127 MB, checked against pinned SHA-256 hashes) into `.gradle/voice/` and packages them, which makes the APK about 216 MB. Two of them are then rebuilt from the recipes in `voice/`, which make each step return only what is new. The audio is the same, and in a cloud test it took less than half the time. The model and the voice recording are CC-BY-4.0; `app/src/main/assets/voice/README.txt` has the credits. `ArcPronunciation` writes numbers, prices and dates as words first, because the model garbles some of them.

## Running the app by asking

Tell Arc to do what you would otherwise tap, by text or in voice chat: **“create a channel called Fitness”**, **“start a call”**, **“turn on the wake word and go to gym”**, **“open settings”**, **“switch your model to …”**, **“turn off Slack handoffs”**, **“copy your last reply”**. **“App commands”** lists what it can do. Plain requests like these are understood on the phone, without the model, so they also work offline. A message that says it another way goes to the model, which can propose one command at a time; you can also type a command yourself, such as `/wake on` or `/channel create Fitness | leg day`. `ArcAppControl` holds the full list.

- Only your own message can cause an action. A command from the model runs only if one of your messages in that turn names the thing, the change and every name used. Nothing in a reply, a lookup, an agent's answer or an earlier turn counts.
- Arc asks first before it deletes a channel or widens what it may post in Slack. Only a yes in your next message in that channel, within ten minutes, goes ahead.
- Saved keys have no command. Arc won't read out, send or change them, and opens Settings instead. A settings summary says only whether each key is saved.
- Screens open and voice chat starts once Arc has answered, and only if you're still in the app or return within a minute.
- **“Stop”** ends what Arc is working on.

## Connections

- **OpenRouter:** Set an API key and model in **Settings**. Slack handoffs need a tool-calling model; without configured tools Arc does not request tool calling. OpenRouter plans Arc's steps and can assess Boris's returned research, but Arc does not send web searches or fetch requests through OpenRouter. The planner is told the phone's date, time and time zone. When a request fails because the model is busy or the connection drops, Arc asks once more. With a free model (its name ends in `:free`), OpenRouter may answer with another free model instead of failing, never with a paid one. Planner calls have a 110-second deadline and a 1 MiB response limit. Grading calls have a 13-second deadline.
- **Hermes:** Handles supported tasks on the laptop. Configure its Slack member ID below. Arc 0.6.1 removes the direct gateway connection; old gateway settings and credentials are not used.
- **Web:** Arc looks public facts up itself, without a key or an agent. Weather comes from [Open-Meteo](https://open-meteo.com/) (free for non-commercial use), which gets the place's name. Everything else is a DuckDuckGo search, or Bing when DuckDuckGo doesn't answer, plus the first two pages found. The search words are the planner's; Arc refuses private requests, recognizable credentials and long numbers such as phone or card numbers. If the planner answers a question about changing facts (weather, news, prices, latest versions) from memory, Arc looks first and asks it again. If nothing could be read, Arc says so instead of guessing. Only `https` pages on public addresses are opened, page text is untrusted input to the planner, and it is never saved to the chat. These sites see the phone's IP address.
- **Boris:** For your email and calendar, and for public research when you name him or Arc's own lookup fails. Configure Boris's Slack member ID and approve the selected channel. Arc refuses to send queries containing recognizable credentials or token-like runs of 12 or more letters and digits containing both. Questions about your email or calendar go straight to Boris, read-only, and never to OpenRouter. Boris needs its own access to those accounts. Requests to send or change something, and other private accounts, are refused.

### Slack handoffs

In **Settings → Slack handoffs**, enter the channel ID and the distinct Slack member IDs for Hermes and Boris, and opt in. In a workspace-wide channel, limited handoffs allow simple city lookups and read-only Calculator or Clock checks. **Allow all supported agent tasks here** also admits laptop observations, supported desktop actions, public research and approved diagnostic follow-ups. This separate opt-in applies only to the selected channel. Its members can see requests and replies. It also covers read-only email and calendar questions, whose answers its members can read, so use a private channel for those. Other private accounts are not included. Arc refuses Slack Connect and externally shared channels. The existing Arc bot token is reused; a replacement is verified with `auth.test` before saving to Android Keystore. Arc checks channel metadata and reads up to ten pages to verify both bots' membership before posting.

If Slack handoffs are off or not configured, Arc reports a blocker without sending a task. Arc rechecks the handoff settings just before posting and sends nothing if they changed during verification. Both agents must accept a direct mention from the Arc bot. For Hermes Slack gateways, restrict the channel and use `allow_bots: mentions`, not `all`. Each request gets its own thread and task ID. Arc keeps the task-ID check for structured replies. If an agent asks for more detail, Arc shows its question. An ordinary reply from the expected agent in the exact thread shows that the agent replied, not that it finished. For bounded public population lookups, a direct answer naming the requested city and its population can finish the task without a status header. Arc straightens curly apostrophes in approved Boris queries. In plain population replies, it accepts either apostrophe and an optional period after a leading St, as in St. John’s. Desktop results still require structured verification. Window placements must cover the requested apps, with no extras, and match any explicit display IDs and window modes. Each placement can cover only one requested app, preferring exact name matches. A reported name can expand the requested name (Google Chrome for Chrome), but cannot shorten it. A joined mode command can apply to the preceding app with a pronoun or no target. For a different app, state its display and mode in a separate clause. If Arc can't match a well-formed layout to the request, it shows what Hermes reported without marking the task complete. **Cancel** stops waiting; it does not retract the message or stop remote work.

Example: **“What's the best 1B model and can I run it on my laptop?”** Arc can look up candidates itself and ask Hermes for specs if needed. A short notice under the chat shows who it asked, and matched replies are used to answer. Arc does not automatically forward an agent's output as instructions to another agent.

## Delegation skills

- **Arc:** Answer advice and general questions directly. Ask when an action's device or target is unclear. Split clear requests across delegates; do not send the transcript or unrelated clauses.
- **Hermes:** Read CPU, RAM, GPU, live reachability or a current CPU temperature when available. Also supports explicit window placement, opening a named installed app, and checking open apps. Hardware checks need a private channel or expanded handoffs in the selected channel. Arc can reuse reported specs for up to seven days, but never reuses a past temperature or reachability reading.
- **Boris:** Answer email and calendar questions read-only, and research public information when asked by name or when Arc can't; don't change accounts or drive the laptop.

Say **“Remember that focus setup means open Calculator on my laptop.”** Arc saves the shortcut without running it. Later, **“focus setup”** uses the same permission and routing checks as the full request. Arc also remembers when Hermes asks for clarification and requests more detail instead of resubmitting the same task. It saves a bounded set of shortcuts and temporary clarification markers locally; no model retraining or permission changes. Say **“Forget delegation lessons”** to clear them. This does not delete conversation history.

## Failures and recovery

- Say **“Show Arc failures.”** The on-device journal keeps recent tool, outcome, reason code, time and elapsed duration, not raw prompts, replies, or credentials. Recent outcome summaries help the planner avoid repeating a failed route; they measure completion and connectivity, not answer quality.
- If Hermes returns an unverifiable result, Arc can ask for permission to have Hermes diagnose it and send corrected evidence. **“Yes, ask Hermes”** grants one follow-up for that failure. The offer expires after ten minutes or on another turn. A timeout alone is not a diagnosis or authorization to retry. The follow-up does not rerun the original task or request changes to files, settings, or permissions.

## Research quality estimates

- Arc may make one short OpenRouter grading call with only the public query and an excerpt of Boris's answer, without chat history or agent labels. The grader cannot browse; these are model estimates based only on supplied evidence, not independent fact checks. Boris's answer to a time-sensitive question (latest, current, today, right now, as of, the time in a city …) appears as soon as Arc reads it, labelled *not checked yet*. Arc never calls such an answer verified: since the grader can't open sources, the reply notes that Arc can't independently confirm it, or, if grading found it unsupported, that the claim is unverified. Notes come before Arc's reply. When a check fails, Arc withholds its own summary, as the gate did before, and keeps only the results already shown and the note. As before, the current turn's planner and grader receive an excerpt of Boris's results. Later turns don't recall Boris's raw results, only Arc's final reply, and not even that if it repeats a Boris result alongside sensitive text. If no Boris answer was shown, an unsupported current claim is withheld. No extra agent requests are made just to learn. The app stores bounded scores, topic labels, route names, and timestamps locally. Say **“Show Arc learning”** to inspect scores or **“Reset Arc learning”** to clear them without touching chat history. These scores do not select between routes.

## Background work and privacy

- An Android foreground service owns active work, so Activity pause or recreation does not cancel it. Grant notifications for progress and cancellation outside Arc. Each agent result is saved to the conversation as soon as Arc reads it, so a slow or failed planner or grading call can't hide it. When every step succeeded and the final reply stands on its own, with Boris's source link intact, it is shown instead of those results so the answer doesn't appear twice (they stay in the phone's database); otherwise they stay and the final reply adds only new text. In voice chat the reply is read aloud on-device, any verification warning first and then everything in the order the chat shows it; **Stop** in the app or notification ends the reading. Lock-screen notifications contain no request or result text.
- Slack handoffs poll for replies for two minutes, retrying temporary read failures during that window. A final result can settle the task even if Arc could only read part of the thread, including when a later page fails. If it hasn't found a result and still can't read the full thread at the deadline, Arc reports a read failure. A definite send rejection is reported as not sent; if Slack didn't confirm delivery, check the original channel before retrying. Arc marks truncated long text results, omits links cut by truncation, and rejects oversized structured results as unverified. If Android kills the app process, Arc surfaces interruption rather than replaying the request or claiming success.
- Credentials remain Keystore-backed. Conversation history stays in the existing app-private SQLite database; it is not separately encrypted. The unified transcript includes old route history, but only `openrouter` history can be recalled into OpenRouter. Arc sends only the relevant task to the approved Slack channel, not prior chat or mailbox clauses.

## Build and test

Use JDK 17+ and SDK Platform 36. From `android/`:

```sh
./gradlew assembleDebug assembleDebugAndroidTest lintDebug
out=$(mktemp -d)
javac -d "$out" app/src/main/java/dev/horizon/voice/{ArcOrchestrator,ArcDelegationSkills,SlackTaskSession,ArcReplyFormat,ArcHarness,ArcRoutingLearning,ArcDelivery,DesktopResultLabel,DesktopPlacement,ArcVoiceChat,ArcPronunciation,ArcInbox,ArcAppControl,ArcWebLookup}.java \
  tests/{ArcOrchestratorTest,SlackTaskSessionTest,ArcReplyFormatTest,ArcHarnessTest,ArcRoutingLearningTest,ArcDeliveryTest,DesktopResultLabelTest,DesktopPlacementTest,ArcVoiceChatTest,ArcPronunciationTest,ArcInboxTest,ArcAppControlTest,ArcWebLookupTest}.java
java -cp "$out" dev.horizon.voice.ArcOrchestratorTest
java -cp "$out" dev.horizon.voice.SlackTaskSessionTest
java -cp "$out" dev.horizon.voice.ArcReplyFormatTest
java -cp "$out" dev.horizon.voice.ArcHarnessTest
java -cp "$out" dev.horizon.voice.ArcRoutingLearningTest
java -cp "$out" dev.horizon.voice.ArcDeliveryTest
java -cp "$out" dev.horizon.voice.DesktopResultLabelTest
java -cp "$out" dev.horizon.voice.DesktopPlacementTest
java -cp "$out" dev.horizon.voice.ArcVoiceChatTest
java -cp "$out" dev.horizon.voice.ArcPronunciationTest
java -cp "$out" dev.horizon.voice.ArcInboxTest
java -cp "$out" dev.horizon.voice.ArcAppControlTest
java -cp "$out" dev.horizon.voice.ArcWebLookupTest
```

The APK is at `app/build/outputs/apk/debug/app-debug.apk`. For an x86_64 disposable emulator, add `-ParcEmulator` to include its existing wake-word runtime ABI. `connectedAndroidTest` is guarded; use `-PallowConnectedAndroidTest=true` only after confirming the disposable emulator is the **only** connected ADB device. Never run instrumentation on the configured Pixel. Update that phone in place with `adb install -r`; never uninstall or clear app data.

## Arc wake word

Open the menu, then **Settings → Voice → Turn on wake word** to opt in. The microphone foreground service needs microphone and notification permissions and can be stopped from Settings or its notification. If microphone permission was removed, Arc turns wake listening off and shows why when you open the app. Sherpa-onnx 2.0.3 with the packaged GigaSpeech keyword model processes snippets of audio on-device without saving or sending them. A match triggers an Arc greeting and opens voice chat, so you can keep talking after the first answer. If Arc is minimized, tap the notification to open it. Voice chat uses Android's speech recognizer, which may use a remote service. Wake listening pauses while Arc handles a turn; if Arc is minimized when the reply finishes, or the process restarts, listening resumes the next time Arc opens if it is still enabled and has permission.

The wake runtime and model are Apache-2.0 licensed. Model: `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01`. The vendored `app/libs/sherpa-onnx-static-link-onnxruntime-2.0.3.aar` has its own ONNX Runtime built in, so it can't clash with the one the speaking voice uses. It keeps only the `arm64-v8a` and `x86_64` libraries the build packages; the upstream x86 and armeabi-v7a libraries were removed.
