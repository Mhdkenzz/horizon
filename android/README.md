# Horizon Voice Android app

This is a native Android app for the Pixel 8a. It calls OpenRouter directly, uses OpenRouter's hosted web search/fetch tools, and can post questions as the signed-in Slack user to a shared channel. Replies are read aloud with Android text-to-speech.

## One-time setup in the app

1. Enter an OpenRouter API key and a tool-capable model ID, then tap **Save settings**. The key is encrypted with an AES key held in Android Keystore and is not included in the APK.
2. Create a Slack public-client app in the same workspace. Enable PKCE and add `dev.horizon.voice://slack-callback` as a redirect URI. Add the user scopes `chat:write`, `channels:history`, and `groups:history`; the app only requests user scopes.
3. Enter the Slack client ID, bridge channel ID, and the Slack member IDs for the Horizon and Boris agents. Save, then tap **Connect Slack** and authorize the app.
4. Choose OpenRouter, Horizon, Boris, or both. Ask by typing or pressing the microphone button. Slack requests are posted in their own thread and the app waits up to 90 seconds for the selected agent(s).

## Build

The project currently has no Gradle wrapper. Install JDK 17 or later, Gradle 8.13 or later, and Android SDK Platform 36. From this folder, run:

```sh
gradle assembleDebug
```

The debug APK is written to `app/build/outputs/apk/debug/app-debug.apk`.

## Current limits

- Voice input is press-to-talk. It uses Android's configured speech recognition service; always-on local wake-word detection is not included yet.
- Keep the app in the foreground while speaking and waiting for a Slack reply. Android may stop background microphone work.
- Use a model that supports OpenRouter server tools for web search and page fetch.
- This app stores chat turns only in the current app session; durable conversation history is not implemented yet.
