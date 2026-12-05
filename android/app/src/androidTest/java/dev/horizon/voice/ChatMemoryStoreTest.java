package dev.horizon.voice;

import android.content.Context;
import android.test.InstrumentationTestCase;

import java.lang.reflect.Constructor;
import java.lang.reflect.Method;

public final class ChatMemoryStoreTest extends InstrumentationTestCase {
    public void testOldTurnIsRecalledAfterAutomaticSessionRotation() throws Exception {
        Class<?> storeType;
        try {
            storeType = Class.forName("dev.horizon.voice.ChatMemoryStore");
        } catch (ClassNotFoundException missing) {
            fail("ChatMemoryStore is not implemented yet");
            return;
        }

        Context context = getInstrumentation().getTargetContext();
        String databaseName = "memory-test-" + System.nanoTime() + ".db";
        Constructor<?> constructor = storeType.getConstructor(
                Context.class, String.class, int.class, long.class);
        Object store = null;
        try {
            store = constructor.newInstance(context, databaseName, 48, 6 * 60 * 60 * 1000L);
            Method beginTurn = storeType.getMethod(
                    "beginTurn", String.class, String.class, long.class);
            Method completeTurn = null;
            long now = System.currentTimeMillis();

            Object firstTurn = beginTurn.invoke(store,
                    "My blue bicycle is called Comet", "openrouter", now);
            completeTurn = storeType.getMethod(
                    "completeTurn", firstTurn.getClass(), String.class, long.class);
            completeTurn.invoke(store, firstTurn, "It is named Comet.", now + 1);
            long firstSession = (Long) firstTurn.getClass().getMethod("getSessionId").invoke(firstTurn);

            storeType.getMethod("close").invoke(store);
            store = constructor.newInstance(context, databaseName, 48, 6 * 60 * 60 * 1000L);
            Object secondTurn = beginTurn.invoke(store,
                    "What was the blue bike called?", "openrouter", now + 2000);
            long secondSession = (Long) secondTurn.getClass().getMethod("getSessionId").invoke(secondTurn);
            assertTrue("A full session should rotate to a fresh session", firstSession != secondSession);

            Object contextResult = storeType.getMethod(
                    "buildContext", secondTurn.getClass(), String.class)
                    .invoke(store, secondTurn, "What was the blue bike called?");
            String recalled = (String) contextResult.getClass().getMethod("getRecalledText")
                    .invoke(contextResult);
            assertTrue("Relevant prior exchange should be recalled", recalled.contains("Comet"));
            assertTrue("Recalled memory must stay within its character budget", recalled.length() <= 7000);
        } catch (NoSuchMethodException missing) {
            fail("ChatMemoryStore is missing a required session or retrieval API: " + missing.getMessage());
        } finally {
            if (store != null) storeType.getMethod("close").invoke(store);
            context.deleteDatabase(databaseName);
        }
    }

    public void testMemoryDoesNotCrossRoutes() throws Exception {
        Class<?> storeType = Class.forName("dev.horizon.voice.ChatMemoryStore");
        Context context = getInstrumentation().getTargetContext();
        String databaseName = "memory-route-test-" + System.nanoTime() + ".db";
        Constructor<?> constructor = storeType.getConstructor(
                Context.class, String.class, int.class, long.class);
        Object store = null;
        try {
            store = constructor.newInstance(context, databaseName, 48, 6 * 60 * 60 * 1000L);
            Method beginTurn = storeType.getMethod("beginTurn", String.class, String.class, long.class);
            long now = System.currentTimeMillis();
            Object slackTurn = beginTurn.invoke(store,
                    "The private project codename is Aspen", "boris-slack", now);
            storeType.getMethod("completeTurn", slackTurn.getClass(), String.class, long.class)
                    .invoke(store, slackTurn, "Understood: Aspen.", now + 1);

            Object openRouterTurn = beginTurn.invoke(store,
                    "What was the project codename?", "openrouter", now + 2000);
            Object contextResult = storeType.getMethod(
                    "buildContext", openRouterTurn.getClass(), String.class)
                    .invoke(store, openRouterTurn, "What was the project codename?");
            String recalled = (String) contextResult.getClass().getMethod("getRecalledText")
                    .invoke(contextResult);
            assertFalse("Slack memory must not be forwarded to the OpenRouter route", recalled.contains("Aspen"));
        } finally {
            if (store != null) storeType.getMethod("close").invoke(store);
            context.deleteDatabase(databaseName);
        }
    }
}
