# Horizon Voice Android app

This is a native Android app for the Pixel 8a. It calls OpenRouter directly, uses OpenRouter's hosted web search/fetch tools, and can post messages as the Arc Slack bot to a shared channel while mentioning Hermes and Boris. Replies are read aloud with Android text-to-speech.

## One-time setup in the app

1. Enter an OpenRouter API key and a tool-capable model ID, then tap **Save settings**. The key is encrypted with an AES key held in Android Keystore and is not included in the APK.
2. Create a Slack app in the same workspace. Enable PKCE and add `dev.horizon.voice://slack-callback` as a redirect URI. Configure the bot scopes `chat:write`, `channels:history`, `groups:history`, and `users:read`.
3. Enter the Slack client ID and bridge channel ID. The Hermes and Boris target fields default to `Muhammed Kenz` and `muhammedkenz2020-boris`. Save, then tap **Connect Slack** and approve Arc's bot permissions. The app resolves those names to Slack member IDs so mentions notify the intended users.
4. Choose Auto, OpenRouter, Hermes, Boris, or both. Auto routes explicit Slack commands such as “Send hi to Kenz in Slack” to the matching target. Slack messages are posted in their own thread as the Arc bot with only the message content and target mention; the app waits up to 90 seconds for selected agent replies.

The Slack message is authored by the Arc bot. Its OAuth token is stored encrypted with Android Keystore on the phone; do not put a bot token in the APK.

## Build

Install JDK 17 or later and Android SDK Platform 36. From this folder, run:

```sh
./gradlew assembleDebug
```

The debug APK is written to `app/build/outputs/apk/debug/app-debug.apk`.

## Current limits

- Voice input is press-to-talk. It uses Android's configured speech recognition service; always-on local wake-word detection is not included yet.
- Keep the app in the foreground while speaking and waiting for a Slack reply. Android may stop background microphone work.
- Use a model that supports OpenRouter server tools for web search and page fetch.

## Local conversation memory

Every submitted user message and successful assistant reply is stored in an app-private SQLite database. FTS4 indexes messages locally; the app searches matching turns at request time and combines up to four recalled exchanges with a bounded recent-history window. Retrieval is scoped to the selected route so Slack conversations are not silently sent to the OpenRouter route, or vice versa.

A route starts a fresh session after four hours idle or when the session grows past 48,000 characters. Requests use a 22,000-character context budget; this is a conservative character limit, not an exact tokenizer count. Recent exchanges are kept first, then relevant older turns are added by lexical match and recency. When there is no lexical match, the last two turns from the previous session are used as a continuity fallback. FTS4 is keyword-based, not semantic; paraphrases can be missed.

The database remains local in the app sandbox and is not encrypted with the app's credential Keystore key. Retrieved excerpts are sent to the selected OpenRouter or Slack route as part of that request, so avoid sensitive content when using a provider that disallows it. No new runtime library is required; storage and search use Android's SQLite support.

## Wake-word implementation notes

Wake-word listening needs a separate, continuously running **on-device keyword detector**. `SpeechRecognizer` is suitable for the current press-to-talk utterance, but Android documents that it is not intended for continuous recognition and may send audio to a remote recognition service. Repeatedly restarting it is not a reliable or privacy-preserving wake-word detector.

Android's low-power always-on DSP path is exposed through the system-selected `VoiceInteractionService`, with an enrolled keyphrase model and supported device hardware. This app is currently a regular activity app, so it cannot simply open that path. The alternative is a local detector model/library reading microphone audio in a microphone foreground service with a persistent notification. The user must grant microphone permission and explicitly start listening while the app is visible; a microphone foreground service cannot generally be started later from the background. Press-to-talk should remain available independently.

For Android 17 specifically, the current project compiles against API 36 and targets API 35, so it does not yet opt into Android 17's API 37 target behavior. Before targeting API 37, install Platform 37 and validate the microphone foreground-service lifecycle on the Pixel 8a. Android 17 tightens background audio access for apps targeting API 37; a foreground service started from the background does not automatically receive while-in-use microphone access. These rules make a notification-controlled, user-started service part of the design, not an optional workaround.

The wake phrase is set to **Arc**, but its local detector is not implemented yet. Add the detector as a user-configured feature and keep press-to-talk available. The service should pass short PCM frames to the local detector, discard them immediately, and only hand off to the existing speech-recognition flow after a match. No continuous audio should be uploaded to OpenRouter or Slack.
