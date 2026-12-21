package dev.horizon.voice;

import android.content.Context;
import android.test.InstrumentationTestCase;

public final class ChatMemoryStoreTest extends InstrumentationTestCase {
    private static final long IDLE_TIMEOUT_MS = 6 * 60 * 60 * 1000L;

    public void testOldTurnIsRecalledAfterAutomaticSessionRotation() throws Exception {
        Context context = getInstrumentation().getTargetContext();
        String databaseName = "memory-test-" + System.nanoTime() + ".db";
        ChatMemoryStore store = new ChatMemoryStore(context, databaseName, 48, IDLE_TIMEOUT_MS);
        try {
            long now = System.currentTimeMillis();
            ChatMemoryStore.Turn firstTurn = store.beginTurn("My blue bicycle is called Comet", "openrouter", now);
            store.completeTurn(firstTurn, "It is named Comet.", now + 1);
            long firstSession = firstTurn.getSessionId();

            store.close();
            store = new ChatMemoryStore(context, databaseName, 48, IDLE_TIMEOUT_MS);
            ChatMemoryStore.Turn secondTurn = store.beginTurn("What was the blue bike called?", "openrouter", now + 2000);
            assertTrue("A full session should rotate to a fresh session", firstSession != secondTurn.getSessionId());

            String recalled = store.buildContext(secondTurn, "What was the blue bike called?").getRecalledText();
            assertTrue("Relevant prior exchange should be recalled", recalled.contains("Comet"));
            assertTrue("Recalled memory must stay within its character budget", recalled.length() <= 7000);
        } finally {
            store.close();
            context.deleteDatabase(databaseName);
        }
    }

    public void testMemoryDoesNotCrossRoutes() throws Exception {
        Context context = getInstrumentation().getTargetContext();
        String databaseName = "memory-route-test-" + System.nanoTime() + ".db";
        ChatMemoryStore store = new ChatMemoryStore(context, databaseName, 48, IDLE_TIMEOUT_MS);
        try {
            long now = System.currentTimeMillis();
            ChatMemoryStore.Turn slackTurn = store.beginTurn("The private project codename is Aspen", "boris-slack", now);
            store.completeTurn(slackTurn, "Understood: Aspen.", now + 1);

            ChatMemoryStore.Turn openRouterTurn = store.beginTurn("What was the project codename?", "openrouter", now + 2000);
            String recalled = store.buildContext(openRouterTurn, "What was the project codename?").getRecalledText();
            assertFalse("Slack memory must not be forwarded to the OpenRouter route", recalled.contains("Aspen"));
        } finally {
            store.close();
            context.deleteDatabase(databaseName);
        }
    }
}
