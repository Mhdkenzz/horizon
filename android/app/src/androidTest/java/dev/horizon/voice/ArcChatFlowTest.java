package dev.horizon.voice;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.ParcelFileDescriptor;
import android.os.SystemClock;
import android.test.InstrumentationTestCase;
import android.view.View;
import android.view.ViewGroup;
import android.widget.EditText;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.net.URLConnection;
import java.net.URLStreamHandler;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.FutureTask;

/**
 * The chat as the user sees it, with OpenRouter and Slack faked inside the app's process. It writes fake credentials
 * and settings, so it must only ever run on a disposable emulator.
 */
public final class ArcChatFlowTest extends InstrumentationTestCase {
    private static final String CHANNEL = "C12345678", ARC = "UARC00000", HERMES = "UHERMES00", BORIS = "UBORIS000";
    private static volatile long modelMs, agentMs;
    private static volatile boolean slackDown, askBoris, webDown;
    /** What the model was sent, oldest first. */
    private static final List<String> sentToModel = new java.util.concurrent.CopyOnWriteArrayList<>();
    private static volatile String task = "", appCommand = "";
    private static boolean faked;

    private MainActivity activity;
    private String animatorScale;

    @Override protected void setUp() throws Exception {
        super.setUp();
        modelMs = 300;
        agentMs = 300;
        slackDown = false;
        webDown = false;
        askBoris = false;
        appCommand = "";
        if (!faked) URL.setURLStreamHandlerFactory(protocol -> "https".equals(protocol) ? new FakeHttps() : null);
        faked = true;
        // CI emulators often turn animations off, and Arc then skips them.
        animatorScale = shell("settings get global animator_duration_scale").trim();
        shell("settings put global animator_duration_scale 1");
        Context context = getInstrumentation().getTargetContext();
        context.getSharedPreferences("settings", Context.MODE_PRIVATE).edit().clear()
                .putBoolean("asked_task_notifications", true).putBoolean("slack_delegation_enabled", true)
                .putString("slack_channel", CHANNEL).putString("slack_expanded_channel", CHANNEL)
                .putString("slack_hermes_member", HERMES).putString("slack_boris_member", BORIS)
                .putString("slack_bot_user_id", ARC).putString("slack_bot_id", SlackClient.ARC_BOT_ID).commit();
        SecretStore secrets = new SecretStore(context);
        secrets.put("openrouter_key", "fake");
        secrets.put("slack_bot_access", "fake");
        activity = (MainActivity) getInstrumentation().startActivitySync(
                new Intent(context, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        waitFor("animations on", 5_000, ArcMotion::enabled);
        SystemClock.sleep(500);
    }

    @Override protected void tearDown() throws Exception {
        if (activity != null) {
            getInstrumentation().runOnMainSync(() -> ArcTaskService.cancel(activity));
            waitFor("Arc to stop", 30_000, () -> !ArcTaskService.isActive());
            getInstrumentation().runOnMainSync(activity::finish);
        }
        Context context = getInstrumentation().getTargetContext();
        SharedPreferences settings = context.getSharedPreferences("settings", Context.MODE_PRIVATE);
        settings.edit().clear().commit();
        SecretStore secrets = new SecretStore(context);
        secrets.remove("openrouter_key");
        secrets.remove("slack_bot_access");
        shell("null".equals(animatorScale) ? "settings delete global animator_duration_scale"
                : "settings put global animator_duration_scale " + animatorScale);
        super.tearDown();
    }

    public void testSentMessageIsThereInTheSameTapAndRises() throws Exception {
        modelMs = 2_500;
        String text = unique("hello");
        View bubble = onMain(() -> {
            send(text);
            return message(text);
        });
        assertNotNull("On screen before the tap has finished", bubble);
        // Positions as drawn, since the bubble rides on the list, which moves too.
        int lowest = 0, at = 0;
        for (long until = SystemClock.elapsedRealtime() + 1_500; SystemClock.elapsedRealtime() < until; SystemClock.sleep(8)) {
            at = onMain(() -> {
                int[] place = new int[2];
                bubble.getLocationOnScreen(place);
                return place[1];
            });
            lowest = Math.max(lowest, at);
        }
        assertTrue("Rises from the composer, moved " + (lowest - at), lowest - at > 20);
        assertEquals("Lands", 0f, onMain(bubble::getTranslationY), .5f);
        assertSame("Saving it keeps the same bubble", bubble, onMain(() -> message(text)));
    }

    public void testQuickMessagesGetOneReply() throws Exception {
        String[] sent = {unique("one"), unique("two"), unique("three")};
        for (String text : sent) {
            onMain(() -> { send(text); return null; });
            assertNotNull(text + " shows at once", onMain(() -> message(text)));
            SystemClock.sleep(250);
        }
        waitFor("the reply", 30_000, () -> !ArcTaskService.isActive());
        List<ChatMemoryStore.Message> saved;
        try (ChatMemoryStore memory = new ChatMemoryStore(activity)) { saved = memory.getArcMessages(ArcChannels.MAIN); }
        int size = saved.size();
        for (int i = 0; i < 3; i++) assertEquals(sent[i], saved.get(size - 4 + i).getContent());
        assertEquals("assistant", saved.get(size - 1).getRole());
    }

    public void testStepNoticeLeavesAfterFiveSeconds() throws Exception {
        askBoris = true;
        agentMs = 9_000;
        onMain(() -> { send("ask Boris the weather in Chicago"); return null; });
        View pill = activity.findViewById(R.id.arc_task_activity);
        waitFor("the Boris step", 20_000, () -> onMain(() -> ArcTaskService.step().startsWith("Boris") && pill.isShown()));
        long shown = SystemClock.elapsedRealtime();
        waitFor("the notice to leave", 8_000, () -> onMain(() -> !pill.isShown()));
        long stayed = SystemClock.elapsedRealtime() - shown;
        assertTrue("Stayed " + stayed + " ms", stayed > 4_000 && stayed < 7_000);
        assertTrue("Left while Boris was still working", onMain(() -> ArcTaskService.step().startsWith("Boris")));
        waitFor("typing dots", 2_000, () -> onMain(() -> activity.findViewById(R.id.thinking_indicator).isShown()));
    }

    public void testArcLooksUpWhatItCannotKnow() throws Exception {
        sentToModel.clear();
        String reply = ask("what's the weather in Chicago");
        assertTrue(reply, reply.contains("Got it."));
        assertEquals("Asked, looked, and asked again with the weather", 2, sentToModel.size());
        assertFalse(sentToModel.get(0).contains("Open-Meteo"));
        assertTrue(sentToModel.get(1), sentToModel.get(1).contains("Weather in Chicago, United States") && sentToModel.get(1).contains("arc-looks-first"));
        try (ChatMemoryStore memory = new ChatMemoryStore(activity)) {
            for (ChatMemoryStore.Message saved : memory.getArcMessages(ArcChannels.MAIN)) {
                assertFalse("What Arc read isn't put in the chat", saved.getContent().contains("feels like"));
            }
        }
        webDown = true;
        assertEquals(ArcDelivery.NOT_LOOKED_UP, ask("what's the weather in Oslo"));
        sentToModel.clear();
        assertTrue(ask("what should I cook today").contains("Got it."));
        assertEquals("No lookup for what Arc knows", 1, sentToModel.size());
    }

    public void testErrorsStayInTheChat() throws Exception {
        askBoris = true;
        slackDown = true;
        String text = unique("ask Boris the weather in Chicago");
        onMain(() -> { send(text); return null; });
        waitFor("the turn to end", 60_000, () -> !ArcTaskService.isActive());
        SystemClock.sleep(500);
        ViewGroup transcript = transcript();
        // The last child holds the typing dots; the one before it is the last message.
        String error = onMain(() -> texts(transcript.getChildAt(transcript.getChildCount() - 2)));
        assertFalse("An error follows the request", error.contains(text));
        assertFalse(error.trim().isEmpty());
        SystemClock.sleep(7_000);
        assertEquals("Still there after the notices would have gone", error,
                onMain(() -> texts(transcript.getChildAt(transcript.getChildCount() - 2))));
    }

    public void testArcRunsItsOwnApp() throws Exception {
        String name = "Trip " + SystemClock.elapsedRealtime();
        assertTrue(ask("create a channel called " + name).contains(name));
        assertEquals("New channel is open", name, ArcChannels.current(activity).name);
        ask("go to the main channel");
        assertEquals(ArcChannels.MAIN, ArcChannels.currentId(activity));

        assertTrue(ask("delete the " + name + " channel").contains("can't bring it back"));
        assertNotNull("Waits for a yes", ArcChannels.find(activity, name));
        ask("no");
        assertNotNull(ArcChannels.find(activity, name));
        ask("yes");
        assertNotNull("A yes after a no deletes nothing", ArcChannels.find(activity, name));
        ask("delete the " + name + " channel");
        ask("yes, delete it");
        assertNull("Deleted", ArcChannels.find(activity, name));
    }

    public void testDeletesTheChannelItIsIn() throws Exception {
        String name = "Trip " + SystemClock.elapsedRealtime();
        ask("create a channel called " + name);
        long id = ArcChannels.currentId(activity);
        ask("delete this channel");
        assertNotNull(ArcChannels.find(activity, name));
        onMain(() -> { send("yes"); return null; });
        waitFor("the channel to go", 10_000, () -> !ArcTaskService.isActive() && ArcChannels.byId(ArcChannels.all(activity), id) == null);
        assertEquals(ArcChannels.MAIN, ArcChannels.currentId(activity));
    }

    public void testWakeWordByText() throws Exception {
        SharedPreferences settings = activity.getSharedPreferences("settings", Context.MODE_PRIVATE);
        ask("turn on the wake word");
        assertTrue(settings.getBoolean("wake_enabled", false));
        waitFor("the wake word to listen", 10_000, WakeWordService::isActive);
        ask("turn off the wake word");
        assertFalse(settings.getBoolean("wake_enabled", true));
        waitFor("the wake word to stop", 10_000, () -> !WakeWordService.isActive());
    }

    public void testKeysStayInSettings() throws Exception {
        assertFalse(ask("read out my openrouter key").contains("fake"));
        waitFor("Settings", 5_000, () -> onMain(() -> activity.findViewById(R.id.setup_panel).isShown()));
        onMain(() -> { activity.setSettingsOpen(false); return null; });
        ask("switch your model to test/other-model");
        ask("open settings");
        waitFor("Settings with the new model", 5_000, () -> onMain(() -> activity.findViewById(R.id.setup_panel).isShown()
                && texts(activity.findViewById(R.id.setup_panel)).contains("test/other-model")));
        assertFalse(onMain(() -> texts(activity.findViewById(R.id.setup_panel))).contains("fake"));
        onMain(() -> { activity.setSettingsOpen(false); return null; });
    }

    public void testStartsVoiceChatByText() throws Exception {
        View panel = activity.findViewById(R.id.voice_chat_panel);
        boolean[] opened = {false};
        // An emulator without speech recognition closes it again at once.
        onMain(() -> { panel.getViewTreeObserver().addOnGlobalLayoutListener(() -> opened[0] |= panel.isShown()); return null; });
        assertTrue(ask("start a call").contains("voice chat"));
        waitFor("voice chat", 5_000, () -> onMain(() -> opened[0] |= panel.isShown()));
        onMain(() -> { activity.findViewById(R.id.voice_chat_end).performClick(); return null; });
    }

    public void testModelOnlyDoesWhatTheMessageAsksFor() throws Exception {
        SharedPreferences settings = activity.getSharedPreferences("settings", Context.MODE_PRIVATE);
        appCommand = "wake on";
        ask("which channel is best for learning guitar");
        assertFalse("The user didn't ask for it", settings.getBoolean("wake_enabled", false));
        ask("sick of tapping, get the wake word thing on");
        assertTrue("Asked in other words", settings.getBoolean("wake_enabled", false));
        appCommand = "";
        ask("turn off the wake word");
    }

    /** Sends a message and returns Arc's reply, once Arc is done. */
    private String ask(String text) throws Exception {
        onMain(() -> { send(text); return null; });
        long channel = ArcTaskService.channel();
        waitFor("the answer to: " + text, 30_000, () -> !ArcTaskService.isActive());
        getInstrumentation().waitForIdleSync();
        List<ChatMemoryStore.Message> saved;
        try (ChatMemoryStore memory = new ChatMemoryStore(activity)) { saved = memory.getArcMessages(channel); }
        return saved.get(saved.size() - 1).getContent();
    }

    private void send(String text) {
        ((EditText) activity.findViewById(R.id.message_input)).setText(text);
        activity.findViewById(R.id.send_button).performClick();
    }

    private static String unique(String text) { return text + " " + SystemClock.elapsedRealtimeNanos(); }

    private ViewGroup transcript() {
        return (ViewGroup) activity.findViewById(R.id.next_step).getParent().getParent();
    }

    private View message(String text) {
        ViewGroup transcript = transcript();
        for (int i = transcript.getChildCount() - 2; i >= 0; i--) {
            if (texts(transcript.getChildAt(i)).contains(text)) return transcript.getChildAt(i);
        }
        return null;
    }

    private static String texts(View view) {
        if (view instanceof TextView) return ((TextView) view).getText() + "\n";
        StringBuilder all = new StringBuilder();
        if (view instanceof ViewGroup) {
            for (int i = 0; i < ((ViewGroup) view).getChildCount(); i++) all.append(texts(((ViewGroup) view).getChildAt(i)));
        }
        return all.toString();
    }

    private <T> T onMain(Callable<T> work) throws Exception {
        FutureTask<T> task = new FutureTask<>(work);
        getInstrumentation().runOnMainSync(task);
        return task.get();
    }

    private static void waitFor(String what, long ms, Callable<Boolean> done) throws Exception {
        for (long until = SystemClock.elapsedRealtime() + ms; SystemClock.elapsedRealtime() < until; SystemClock.sleep(30)) {
            if (done.call()) return;
        }
        fail("Timed out waiting for " + what);
    }

    private String shell(String command) throws IOException {
        try (InputStream out = new ParcelFileDescriptor.AutoCloseInputStream(
                getInstrumentation().getUiAutomation().executeShellCommand(command))) {
            ByteArrayOutputStream text = new ByteArrayOutputStream();
            for (int b = out.read(); b != -1; b = out.read()) text.write(b);
            return text.toString();
        }
    }

    private static String answer(URL url, String body) throws Exception {
        if (url.getHost().equals("openrouter.ai")) {
            sentToModel.add(body);
            SystemClock.sleep(modelMs);
            JSONArray messages = new JSONObject(body).getJSONArray("messages");
            boolean asked = messages.toString().contains("tool_call_id");
            JSONObject message = new JSONObject().put("role", "assistant");
            if (!appCommand.isEmpty() && !asked) {
                message.put("tool_calls", new JSONArray().put(new JSONObject().put("id", "call_1").put("type", "function")
                        .put("function", new JSONObject().put("name", "arc_app")
                                .put("arguments", new JSONObject().put("request", appCommand).toString()))));
            } else if (askBoris && !asked) {
                message.put("tool_calls", new JSONArray().put(new JSONObject().put("id", "call_1").put("type", "function")
                        .put("function", new JSONObject().put("name", "boris_lookup")
                                .put("arguments", "{\"request\":\"weather in Chicago\"}"))));
            } else message.put("content", askBoris ? "I couldn't get that from Boris." : "Got it.");
            return new JSONObject().put("choices", new JSONArray().put(new JSONObject().put("message", message))).toString();
        }
        if (url.getHost().endsWith("open-meteo.com")) {
            return url.getHost().startsWith("geocoding") ? "{\"results\":[{\"name\":\"Chicago\",\"latitude\":41.85,\"longitude\":-87.65,\"country\":\"United States\"}]}"
                    : "{\"current\":{\"time\":\"2026-01-02T09:15\",\"temperature_2m\":-3.1,\"apparent_temperature\":-8.0,\"relative_humidity_2m\":70,\"weather_code\":3,"
                            + "\"wind_speed_10m\":20.1},\"daily\":{\"time\":[\"2026-01-02\"],\"weather_code\":[3]}}";
        }
        if (slackDown) return "{\"ok\":false,\"error\":\"channel_not_found\"}";
        String path = url.getPath();
        if (path.endsWith("conversations.info")) {
            return "{\"ok\":true,\"channel\":{\"id\":\"" + CHANNEL + "\",\"is_channel\":true,\"is_private\":true}}";
        }
        if (path.endsWith("conversations.members")) {
            return new JSONObject().put("ok", true).put("members", new JSONArray().put(ARC).put(HERMES).put(BORIS)).toString();
        }
        String root = "1700000100.0001";
        if (path.endsWith("chat.postMessage")) {
            task = new JSONObject(body).getString("text").split(" ")[2];
            postedAt = SystemClock.elapsedRealtime();
            return new JSONObject().put("ok", true).put("channel", CHANNEL).put("ts", root).toString();
        }
        JSONArray replies = new JSONArray();
        if (SystemClock.elapsedRealtime() - postedAt >= agentMs) {
            replies.put(new JSONObject().put("user", BORIS).put("thread_ts", root).put("ts", "1700000100.0009")
                    .put("text", "ARC_RESULT " + task + "\nChicago is 28°F and snowing. <https://weather.gov/chi|weather.gov>"));
        }
        return new JSONObject().put("ok", true).put("messages", replies).toString();
    }

    private static volatile long postedAt;

    private static final class FakeHttps extends URLStreamHandler {
        @Override protected URLConnection openConnection(URL url) throws IOException {
            if (!url.getHost().equals("openrouter.ai") && !url.getHost().equals("slack.com") && (webDown || !url.getHost().endsWith("open-meteo.com"))) {
                throw new IOException("No network in this test: " + url.getHost());
            }
            return new HttpURLConnection(url) {
                private final ByteArrayOutputStream sent = new ByteArrayOutputStream();
                private byte[] response;

                @Override public void connect() { }
                @Override public void disconnect() { }
                @Override public boolean usingProxy() { return false; }
                @Override public OutputStream getOutputStream() { return sent; }
                @Override public String getContentType() { return "application/json"; }
                @Override public int getResponseCode() throws IOException {
                    if (response == null) {
                        try { response = answer(url, sent.toString("UTF-8")).getBytes(StandardCharsets.UTF_8); }
                        catch (Exception failed) { throw new IOException(failed); }
                    }
                    return 200;
                }
                @Override public InputStream getInputStream() throws IOException {
                    getResponseCode();
                    return new ByteArrayInputStream(response);
                }
            };
        }
    }
}
