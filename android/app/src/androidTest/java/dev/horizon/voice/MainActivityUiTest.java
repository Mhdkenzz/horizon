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
        assertEquals(View.GONE, composer.getVisibility());
        getInstrumentation().runOnMainSync(toggle::performClick);
        assertEquals(View.GONE, panel.getVisibility());
        assertEquals(View.VISIBLE, composer.getVisibility());
    }

    public void testWakeWordControlIsVisible() {
        Button wakeWord = activity.findViewById(R.id.wake_word_toggle);
        View composer = activity.findViewById(R.id.composer);
        assertNotNull(wakeWord);
        assertNotNull(wakeWord.getContentDescription());
        assertEquals(composer, wakeWord.getParent());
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

    public void testHermesTokenIsMaskedAndNotSavedInViewState() throws Exception {
        Button toggle = activity.findViewById(R.id.setup_toggle);
        getInstrumentation().runOnMainSync(toggle::performClick);
        EditText token = activity.findViewById(R.id.hermes_api_token);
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
                        assertTrue(message.getContent().contains("Gmail wasn't checked"));
                        assertTrue(message.getContent().contains("Outlook wasn't checked"));
                        return;
                    }
                }
                SystemClock.sleep(50);
            }
        }
        fail("The minimized conversation did not receive its final answer");
    }
}
