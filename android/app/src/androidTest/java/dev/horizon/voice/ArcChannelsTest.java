package dev.horizon.voice;

import android.content.Context;
import android.database.sqlite.SQLiteDatabase;
import android.test.InstrumentationTestCase;

import java.util.Collections;
import java.util.List;

public final class ArcChannelsTest extends InstrumentationTestCase {
    private Context context;
    private String database;
    private ChatMemoryStore store;

    @Override protected void setUp() throws Exception {
        super.setUp();
        context = getInstrumentation().getTargetContext();
        database = "channels-test-" + System.nanoTime() + ".db";
    }

    @Override protected void tearDown() throws Exception {
        if (store != null) store.close();
        context.deleteDatabase(database);
        for (ArcChannels.Channel channel : ArcChannels.all(context)) {
            if (channel.name.startsWith("Test ")) ArcChannels.delete(context, channel.id);
        }
        super.tearDown();
    }

    private ChatMemoryStore store() { return store = new ChatMemoryStore(context, database, 48_000, 60_000); }

    private ChatMemoryStore.Turn say(long channel, String text, String reply) {
        long now = System.currentTimeMillis();
        ChatMemoryStore.Turn turn = store.beginTurn(Collections.singletonList(text), "openrouter", now, "turn-" + System.nanoTime(), channel);
        if (reply != null) store.completeTurn(turn, reply, now);
        return turn;
    }

    public void testHistoryFromBeforeChannelsLandsInTheMainOne() {
        SQLiteDatabase old = context.openOrCreateDatabase(database, Context.MODE_PRIVATE, null);
        old.execSQL("CREATE TABLE sessions (_id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL, started_at INTEGER NOT NULL,"
                + "last_activity INTEGER NOT NULL, char_count INTEGER NOT NULL DEFAULT 0, previous_session_id INTEGER NOT NULL DEFAULT -1)");
        old.execSQL("CREATE TABLE messages (_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL, turn_id TEXT NOT NULL,"
                + "role TEXT NOT NULL, route TEXT NOT NULL, content TEXT NOT NULL, created_at INTEGER NOT NULL)");
        old.execSQL("CREATE VIRTUAL TABLE messages_fts USING fts4(content, tokenize=unicode61)");
        old.execSQL("INSERT INTO sessions VALUES (7, 'openrouter', 1, 1, 10, -1)");
        old.execSQL("INSERT INTO messages VALUES (1, 7, 't', 'user', 'openrouter', 'an old question', 1)");
        old.execSQL("INSERT INTO messages VALUES (2, 7, 't', 'assistant', 'openrouter', 'an old answer', 1)");
        old.setVersion(1);
        old.close();

        List<ChatMemoryStore.Message> kept = store().getArcMessages(ArcChannels.MAIN);
        assertEquals(2, kept.size());
        assertEquals("an old answer", kept.get(1).getContent());
        List<ArcChannels.Channel> channels = store.channels();
        assertEquals(1, channels.size());
        assertEquals(ArcChannels.MAIN, channels.get(0).id);
        assertFalse("Old replies aren't news", channels.get(0).unread);
    }

    public void testChannelsKeepToThemselvesAndTheMainOneRemembersAll() {
        long bikes = store().addChannel("Bikes", "", "chat"), bread = store.addChannel("Bread", "", "chat");
        say(bikes, "My blue bicycle is called Comet", "Nice name.");
        assertEquals(2, store.getArcMessages(bikes).size());
        assertEquals(0, store.getArcMessages(bread).size());
        assertEquals(0, store.getArcMessages(ArcChannels.MAIN).size());

        String question = "What is my blue bicycle called?";
        ChatMemoryStore.ContextSnapshot elsewhere = store.buildContext(say(bread, question, null), question);
        assertEquals("", elsewhere.getRecalledText());
        assertEquals(0, elsewhere.getRecentMessages().size());
        assertTrue(store.buildContext(say(ArcChannels.MAIN, question, null), question).getRecalledText().contains("Comet"));
    }

    public void testARepliedChannelIsUnreadUntilShown() {
        long bikes = store().addChannel("Bikes", "", "chat");
        ChatMemoryStore.Turn turn = say(bikes, "hello", null);
        assertFalse("Your own message isn't news", ArcChannels.byId(store.channels(), bikes).unread);
        store.completeTurn(turn, "Hi!", 1);
        assertTrue(ArcChannels.byId(store.channels(), bikes).unread);
        assertFalse(ArcChannels.byId(store.channels(), ArcChannels.MAIN).unread);
        store.markRead(bikes);
        assertFalse(ArcChannels.byId(store.channels(), bikes).unread);
    }

    public void testDeletingAChannelTakesItsMessagesAndNothingElse() {
        long bikes = store().addChannel("Bikes", "", "chat");
        say(bikes, "My blue bicycle is called Comet", "Nice name.");
        say(ArcChannels.MAIN, "My cat is called Pixel", "Cute.");
        store.deleteChannel(bikes);
        assertEquals(1, store.channels().size());
        assertEquals(0, store.getArcMessages(bikes).size());
        assertEquals(2, store.getArcMessages(ArcChannels.MAIN).size());
        String question = "What are my bicycle and cat called?";
        String recalled = store.buildContext(say(ArcChannels.MAIN, question, null), question).getRecalledText();
        assertFalse(recalled.contains("Comet"));
    }

    public void testNamesAreFoundLooselyAndRefusalsExplainThemselves() {
        ArcChannels.Channel channel = ArcChannels.create(context, "  Test garden  plan ", "Beds and seeds", "nonsense");
        assertEquals("Test garden plan", channel.name);
        assertEquals("chat", channel.icon);
        assertEquals(channel.id, ArcChannels.find(context, "test-garden-plan").id);
        refused("There's already a channel called Test garden plan.", () -> ArcChannels.create(context, "TEST GARDEN PLAN", "", ""));
        refused("Give the channel a name.", () -> ArcChannels.create(context, " - ", "", ""));
        refused("The main channel can't be deleted.", () -> ArcChannels.delete(context, ArcChannels.MAIN));

        ArcChannels.update(context, channel.id, "Test Garden Plan", null, "home");
        assertEquals("Beds and seeds", ArcChannels.find(context, "test garden plan").about);
        ArcChannels.open(context, channel.id);
        assertEquals(channel.id, ArcChannels.current(context).id);
        assertTrue(ArcChannels.focus(context, channel.id).contains("Beds and seeds"));
        assertEquals("", ArcChannels.focus(context, ArcChannels.MAIN));
        ArcChannels.delete(context, channel.id);
        assertEquals("Deleting the open channel goes back to the main one", ArcChannels.MAIN, ArcChannels.currentId(context));
        refused("That channel doesn't exist any more.", () -> ArcChannels.open(context, channel.id));
    }

    private static void refused(String reason, Runnable action) {
        try { action.run(); }
        catch (IllegalArgumentException expected) {
            assertEquals(reason, expected.getMessage());
            return;
        }
        fail("Should be refused: " + reason);
    }
}
