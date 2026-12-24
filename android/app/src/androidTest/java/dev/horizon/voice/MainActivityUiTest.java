package dev.horizon.voice;

import android.content.Intent;
import android.os.SystemClock;
import android.test.InstrumentationTestCase;
import android.text.InputType;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;

public final class MainActivityUiTest extends InstrumentationTestCase {
    private MainActivity activity;

    @Override protected void setUp() throws Exception {
        super.setUp();
        // A request left over from the test before would take this one's messages.
        for (long until = SystemClock.elapsedRealtime() + 30_000; ArcTaskService.isActive(); SystemClock.sleep(50)) {
            assertTrue("The last request never ended", SystemClock.elapsedRealtime() < until);
        }
        Intent intent = new Intent(getInstrumentation().getTargetContext(), MainActivity.class);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        activity = (MainActivity) getInstrumentation().startActivitySync(intent);
    }

    @Override protected void tearDown() throws Exception {
        if (activity != null) getInstrumentation().runOnMainSync(() -> activity.finish());
        super.tearDown();
    }

    public void testArcHasOneComposerAndNoManualRoutes() {
        for (String name : new String[]{"route_openrouter", "route_auto", "route_hermes", "route_boris", "route_both"}) {
            int id = activity.getResources().getIdentifier(name, "id", activity.getPackageName());
            assertTrue("No manual destination picker", id == 0 || activity.findViewById(id) == null);
        }
        assertNotNull(activity.findViewById(R.id.message_input));
        assertEquals(View.GONE, activity.findViewById(R.id.arc_task_activity).getVisibility());
    }

    public void testSetupPanelCanBeOpenedAndClosed() throws Exception {
        Button toggle = activity.findViewById(R.id.setup_toggle);
        View panel = activity.findViewById(R.id.setup_panel);
        View composer = activity.findViewById(R.id.composer);
        assertEquals(View.GONE, panel.getVisibility());
        getInstrumentation().runOnMainSync(toggle::performClick);
        assertEquals(View.VISIBLE, panel.getVisibility());
        assertFalse(composer.isShown());
        getInstrumentation().runOnMainSync(toggle::performClick);
        assertEquals(View.GONE, panel.getVisibility());
        assertTrue(composer.isShown());
    }

    public void testWakeWordControlLivesInSettings() {
        Button wakeWord = activity.findViewById(R.id.wake_word_toggle);
        assertNotNull(wakeWord);
        assertNotNull(wakeWord.getContentDescription());
        assertFalse(wakeWord.isShown());
        getInstrumentation().runOnMainSync(activity.findViewById(R.id.setup_toggle)::performClick);
        assertTrue(wakeWord.isShown());
        assertTrue(wakeWord.getMinimumHeight() >= 48 * activity.getResources().getDisplayMetrics().density);
    }

    public void testComposerActionsAreAccessibleAndThumbSized() {
        Button mic = activity.findViewById(R.id.mic_button);
        Button send = activity.findViewById(R.id.send_button);
        assertEquals("Speak", mic.getContentDescription());
        assertEquals("Send message", send.getContentDescription());
        float density = activity.getResources().getDisplayMetrics().density;
        assertTrue(mic.getMinimumHeight() >= 48 * density);
        assertTrue(send.getMinimumWidth() >= 48 * density);
    }

    public void testComposerShowsMicOrSendWithoutAnExtraButton() {
        EditText draft = activity.findViewById(R.id.message_input);
        View mic = activity.findViewById(R.id.mic_button);
        View send = activity.findViewById(R.id.send_button);
        assertTrue(mic.isShown());
        assertFalse(send.isShown());
        getInstrumentation().runOnMainSync(() -> draft.setText("Draft"));
        assertFalse(mic.isShown());
        assertTrue(send.isShown());
        getInstrumentation().runOnMainSync(() -> draft.setText("  "));
        assertTrue(mic.isShown());
        assertFalse(send.isShown());
    }

    public void testVoiceChatStartsFromTheHeaderAndVoicesFromSettings() {
        Button start = activity.findViewById(R.id.voice_chat_button);
        assertEquals("Start voice chat", start.getContentDescription());
        assertTrue(start.isShown());
        assertFalse(activity.findViewById(R.id.voice_chat_panel).isShown());
        getInstrumentation().runOnMainSync(activity.findViewById(R.id.setup_toggle)::performClick);
        assertFalse(start.isShown());
    }

    public void testWakeWordOpensVoiceChat() {
        android.content.SharedPreferences settings = activity.getSharedPreferences("settings", android.content.Context.MODE_PRIVATE);
        settings.edit().putBoolean("wake_enabled", true).putString("wake_token", "test").commit();
        try {
            getInstrumentation().runOnMainSync(() -> {
                activity.onNewIntent(new Intent().putExtra(MainActivity.EXTRA_WAKE_WORD_TRIGGERED, "test")
                        .putExtra(MainActivity.EXTRA_WAKE_GREETING_SPOKEN, true));
                assertTrue(activity.findViewById(R.id.voice_chat_panel).isShown());
            });
        } finally {
            settings.edit().putBoolean("wake_enabled", false).commit();
        }
        getInstrumentation().runOnMainSync(() -> {
            View end = activity.findViewById(R.id.voice_chat_end);
            if (end.isShown()) end.performClick();
        });
        assertFalse(activity.findViewById(R.id.voice_chat_panel).isShown());
    }

    public void testOnlyVoiceChatRepliesAreReadAloud() {
        assertFalse("A typed message must get a silent reply", readsAloud(false));
        assertTrue("Voice chat must answer aloud", readsAloud(true));
    }

    private boolean readsAloud(boolean voiceChat) {
        boolean[] seen = {false, false};
        getInstrumentation().runOnMainSync(() -> seen[0] = ArcTaskService.submit(activity, "hello", voiceChat));
        assertTrue(seen[0]);
        for (long until = SystemClock.elapsedRealtime() + 60_000; ArcTaskService.isActive(); SystemClock.sleep(5)) {
            assertTrue("The reply never ended", SystemClock.elapsedRealtime() < until);
            getInstrumentation().runOnMainSync(() -> seen[1] |= ArcTaskService.speaking() != null);
        }
        return seen[1];
    }

    public void testMessagesSentWhileBusyAreAllAnswered() {
        // Answered on the device, so no credentials or network.
        String first = "show arc failures", second = "Check my email " + SystemClock.elapsedRealtimeNanos();
        // Checked off the main thread, where a failed assertion would crash Arc.
        boolean[] accepted = new boolean[2];
        int[] waiting = new int[1];
        getInstrumentation().runOnMainSync(() -> {
            accepted[0] = ArcTaskService.submit(activity, first);
            accepted[1] = ArcTaskService.submit(activity, second);
            waiting[0] = ArcTaskService.pending().size();
        });
        assertTrue(accepted[0]);
        assertTrue(accepted[1]);
        assertEquals(2, waiting[0]);
        try (ChatMemoryStore memory = new ChatMemoryStore(activity)) {
            long until = SystemClock.elapsedRealtime() + 30_000;
            while (SystemClock.elapsedRealtime() < until) {
                java.util.List<ChatMemoryStore.Message> messages = memory.getArcMessages();
                int size = messages.size();
                if (size >= 4 && second.equals(messages.get(size - 2).getContent())
                        && "assistant".equals(messages.get(size - 1).getRole())) {
                    assertEquals(first, messages.get(size - 4).getContent());
                    return;
                }
                SystemClock.sleep(50);
            }
        }
        fail("The second message was not answered after the first");
    }

    public void testSettingsOnlyOfferSlackForAgentHandoffs() throws Exception {
        Button toggle = activity.findViewById(R.id.setup_toggle);
        getInstrumentation().runOnMainSync(toggle::performClick);
        int oldTokenId = activity.getResources().getIdentifier("hermes_api_token", "id", activity.getPackageName());
        assertTrue("No direct Hermes gateway settings", oldTokenId == 0 || activity.findViewById(oldTokenId) == null);
        EditText token = activity.findViewById(R.id.slack_bot_token);
        assertNotNull(token);
        assertEquals(InputType.TYPE_TEXT_VARIATION_PASSWORD,
                token.getInputType() & InputType.TYPE_TEXT_VARIATION_PASSWORD);
        assertFalse(token.isSaveEnabled());
    }

    public void testMailBlockersAreSavedEvenWhenArcIsMinimized() throws Exception {
        // No credentials or network; this must stay entirely on the disposable emulator.
        String request = "Check Gmail and Outlook for important mail " + SystemClock.elapsedRealtimeNanos();
        getInstrumentation().runOnMainSync(() -> {
            assertTrue(ArcTaskService.submit(activity, request));
            assertTrue(activity.moveTaskToBack(true));
        });
        try (ChatMemoryStore memory = new ChatMemoryStore(activity)) {
            long until = SystemClock.elapsedRealtime() + 6000;
            while (SystemClock.elapsedRealtime() < until) {
                String turnId = null;
                for (ChatMemoryStore.Message message : memory.getArcMessages()) {
                    if (request.equals(message.getContent())) turnId = message.getTurnId();
                    if (message.getTurnId().equals(turnId) && "assistant".equals(message.getRole())) {
                        assertTrue(message.getContent().contains("Nothing was sent"));
                        return;
                    }
                }
                SystemClock.sleep(50);
            }
        }
        fail("The minimized conversation did not receive its final answer");
    }
}
